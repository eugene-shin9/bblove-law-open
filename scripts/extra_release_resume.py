"""Publish and restore the checkpoint state that is absent from the public data ZIPs."""
from contextlib import ExitStack, contextmanager
from datetime import datetime
from json import JSONDecodeError, dumps
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import zipfile

from bblove_extra_collect import (DETAIL_STATE_FILE, EXTRA_DIAGNOSTIC_DEFAULTS, LEGACY_FAILURE_REASON,
                                 SCHEMAS, TARGETS, canonical_day, open_checkpoint)
from bblove_law_all import save, write_outputs, write_raw
from bblove_storage import strict_json
from bblove_tax_p2_collect import MAX_BYTES
from bblove_treaty_collect import LANGUAGES, legacy_multilateral_failure


TAG = re.compile(r'extra-[0-9]{8}-r[0-9]+-a[0-9]+(?:-partial)?')
EXTRA_RAW = re.compile(r'raw/([0-9]{1,12})\.json')
TREATY_RAW = re.compile(r'raw/([0-9]{1,12})/(ko|en)\.json')
COMMON_STATE_FILES = ('catalog.json', 'outcomes.json', 'review.json')
STATE_FILES = (*COMMON_STATE_FILES, DETAIL_STATE_FILE)
TREATY_STATE_FILES = (*COMMON_STATE_FILES, 'run-error.json')


DISCARD_FILE = 'local-checkpoint-discards.json'
MAX_DISCARD_PROGRESS = 3000
GIT_SHA = re.compile(r'[0-9a-f]{40}')


# Accept only fixed codes emitted by the collector and its checkpoint, transport and ledger.
# Exception messages from parsers, the filesystem or subprocesses can contain source data.
COLLECT_ERROR_CODES = frozenset({
    'LAW_OC_NOT_AVAILABLE', 'EXTRA_DAILY_CALLS_INVALID', 'EXTRA_CALL_COUNT_MISMATCH',
    'DAILY_CALL_LEDGER_INVALID', 'DAILY_CALL_LEDGER_IO_FAILED',
    'DAILY_CALL_REMOTE_LEDGER_REQUIRED', 'DAILY_CALL_REMOTE_LEDGER_INVALID',
    'DAILY_CALL_REMOTE_LEDGER_FAILED', 'LAW_ALL_DAILY_CALLS_INVALID',
    'EXTRA_SERIAL_INVALID', 'EXTRA_TOTAL_INVALID', 'EXTRA_DATE_INVALID',
    'EXTRA_OBJECT_MISSING', 'EXTRA_LIST_ROWS_INVALID', 'EXTRA_LIST_ROW_INVALID',
    'EXTRA_CATALOG_TOTAL_MISMATCH', 'EXTRA_CHECKPOINT_INVALID',
    'EXTRA_CHECKPOINT_OUTCOMES_INVALID', 'EXTRA_CHECKPOINT_RAW_INVALID',
    'EXTRA_CHECKPOINT_PRIVACY', 'RESUME_SOURCE_INVALID', 'REQUEST_FAILED_AFTER_RETRIES',
    'EXTRA_DETAIL_OUTAGE',
    'TREATY_CHECKPOINT_RESTART_INVALID', 'TREATY_CHECKPOINT_TOTAL_INVALID',
    'TREATY_CHECKPOINT_ROW_INVALID', 'TREATY_CHECKPOINT_REFRESH_INVALID',
    'TREATY_CHECKPOINT_LIST_INVALID', 'TREATY_CHECKPOINT_RETRY_INVALID',
    'TREATY_CHECKPOINT_OUTCOME_INVALID', 'TREATY_CHECKPOINT_RAW_INVALID',
    'TREATY_CHECKPOINT_PRIVACY',
    'EXTRA_RELEASE_REJECTED', 'EXTRA_RESUME_LOCAL_ONLY', 'RESUME_NO_VALID_RELEASE',
    'RELEASE_VERIFY_FAILED', 'EXTRA_RELEASE_BLOCKED_TARGET',
    'EXTRA_RELEASE_CHECKSUM_INVALID', 'EXTRA_RELEASE_COUNTS_INVALID',
    'EXTRA_RELEASE_INVENTORY', 'EXTRA_RELEASE_MANIFEST_INVALID',
    'EXTRA_RELEASE_TARGET_ERROR_INVALID', 'EXTRA_RESUME_COUNT_INVALID',
    'EXTRA_RESUME_DUPLICATE_MEMBER', 'EXTRA_RESUME_DUPLICATE_RAW',
    'EXTRA_RESUME_MEMBER_INVALID', 'EXTRA_RESUME_MEMBER_LIMIT', 'EXTRA_RESUME_RAW_INVALID',
    'EXTRA_RESUME_RECORDS_MISSING', 'EXTRA_RESUME_STATE_INVALID', 'EXTRA_RESUME_TARGET_INVALID',
    'EXTRA_RESUME_UNEXPECTED_SEED', 'EXTRA_RESUME_UNLISTED_RAW', 'TREATY_RESUME_UNEXPECTED_RAW',
})

COLLECT_ERROR_TYPES = (
    (JSONDecodeError, 'JSON_INVALID'),
    (UnicodeError, 'ENCODING_INVALID'),
    (RecursionError, 'NESTING_LIMIT'),
    (OSError, 'IO_ERROR'),
    (subprocess.SubprocessError, 'SUBPROCESS_ERROR'),
    (LookupError, 'LOOKUP_ERROR'),
    (TypeError, 'TYPE_ERROR'),
    (AttributeError, 'ATTRIBUTE_ERROR'),
    (ValueError, 'INVALID_VALUE'),
)


def collect_failure_reason(exc):
    if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in COLLECT_ERROR_CODES:
        return exc.args[0]
    return next((code for kind, code in COLLECT_ERROR_TYPES if isinstance(exc, kind)),
                'UNEXPECTED_ERROR')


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
                    name = f'{target}/{item.name}'
                    if item.name == DETAIL_STATE_FILE:
                        # Omit stale retries and orphan reasons left by interrupted writes.
                        bundle.writestr(name, dumps(cp.detail_state(), ensure_ascii=False).encode('utf-8'))
                    else:
                        bundle.write(item, name)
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
        # The expanded query generation can start on the old active catalog's date.
        current_scope = int(bool(pending) or not cp.legacy_catalog())
        return (generation.get('day', ''), current_scope, generation.get('restart', 0),
                int(pending is None),
                row['catalog_day'] or '', -retries_left, privacy_decisions, saved, processed, progress, retry_dates)
    return len(seeded_paths(cp)), len(cp.errors), cp.listed, cp.catalog_rows


def local_progress(out, *, validate_raw=False):
    scores, sources, broken = {}, {}, {}
    for target in TARGETS:
        try:
            cp = open_checkpoint(out, target)
            # Treaty score already runs counts(), including raw and run-error validation.
            if validate_raw or target != 'trty':
                row = cp.counts()
                if validate_raw:
                    validate_target(cp, target, row, modern=True)
            scores[target] = score(cp, target)
            sources[target] = ('캐시' if cp.catalog_path.exists() or (cp.out / 'raw').is_dir()
                               else '없음(처음)')
        except OSError:
            raise
        except Exception as exc:
            broken[target] = collect_failure_reason(exc)
    return scores, sources, broken


def raw_document_count(out, target):
    raw = out / target / 'raw'
    if target == 'trty':
        # The Release's received count is per treaty, even when both languages were saved.
        return len({path.parent for path in raw.glob('*/*.json') if path.is_file()})
    return sum(path.is_file() for path in raw.glob('*.json'))


def plan_discards(out, manifest, targets, broken):
    sha = os.environ.get('GITHUB_SHA', '')
    path = out / DISCARD_FILE
    records = strict_json(path.read_bytes()) if path.exists() else {}
    if (not GIT_SHA.fullmatch(sha) or not isinstance(records, dict)
            or any(target not in TARGETS or not isinstance(row, dict)
                   or row.keys() != {'sha', 'count'} or not isinstance(row['sha'], str)
                   or not GIT_SHA.fullmatch(row['sha']) or type(row['count']) is not int
                   or row['count'] < 0 for target, row in records.items())):
        raise ValueError('RESUME_SOURCE_INVALID')
    for target in broken:
        if (target not in targets or manifest['targets'][target]['halted']
                or records.get(target, {}).get('sha') == sha):
            raise ValueError('RESUME_SOURCE_INVALID')
        count = raw_document_count(out, target)
        if count - manifest['targets'][target]['received'] > MAX_DISCARD_PROGRESS:
            raise ValueError('RESUME_SOURCE_INVALID')
        records[target] = {'sha': sha, 'count': count}
    return records


def common_originals(local, remote, target):
    # Derive paths from validated catalogs, never from keys in the receipt file.
    for sid in local.ids.keys() & remote.ids.keys():
        if target == 'trty':
            if local.ids[sid][3] != remote.ids[sid][3]:
                continue
            for lang in LANGUAGES:
                if lang not in local.outcomes(sid) and lang not in remote.outcomes(sid):
                    cached = local.raw_path(sid, lang)
                    yield sid, lang, f'{sid}/{cached.name}', cached, remote.raw_path(sid, lang)
        elif sid not in local.errors and sid not in remote.errors:
            yield sid, None, sid, local.raw_path(sid), remote.raw_path(sid)


def merge_reviews(out, stage, target, replace_target):
    """Keep the winning catalog and its counters. Compare only overlapping receipts."""
    receipt = Path(target) / 'review.json'
    if not (out / receipt).is_file() or not (stage / receipt).is_file():
        return []
    cache = strict_json((out / receipt).read_bytes())
    release = strict_json((stage / receipt).read_bytes())
    winning = release if replace_target else cache
    local, remote = open_checkpoint(out, target), open_checkpoint(stage, target)
    updates = []
    changed = False
    for sid, lang, key, cached, incoming in common_originals(local, remote, target):
        local_day = cache.get('dates', {}).get(key)
        remote_day = release.get('dates', {}).get(key)
        if not local_day or not remote_day:
            continue
        prefer_release = canonical_day(remote_day) > canonical_day(local_day)
        if prefer_release == replace_target or not cached.is_file() or not incoming.is_file():
            continue
        if local.out.is_symlink() or cached.is_symlink() or not cached.resolve().is_relative_to(local.out.resolve()):
            raise ValueError('EXTRA_CHECKPOINT_RAW_INVALID')
        if replace_target:
            if cached.read_bytes() != incoming.read_bytes():
                if target == 'trty':
                    raw, _ = local.read_language(sid, lang)
                else:
                    raw, _ = local.read(key)
                write_raw(incoming, raw)
        else:
            updates.append(incoming.relative_to(stage))
        winning['dates'][key] = max(local_day, remote_day)
        changed = True
    if changed:
        save(stage / receipt, winning)
        if not replace_target:
            updates.append(receipt)
    return updates


def install_checkpoints(out, stage, replacements, records):
    if not replacements:
        return
    out.mkdir(parents=True, exist_ok=True)
    # Keep the originals on the same filesystem until all renames and the
    # discard receipt have succeeded. A failed write can roll back the batch.
    with ExitStack() as rollback:
        for index, target in enumerate(replacements):
            current = out / target
            incoming = stage / target
            if target in TARGETS:
                incoming.mkdir(exist_ok=True)
            if current.exists() or current.is_symlink():
                backup = stage / f'{index}.backup'
                current.replace(backup)
                rollback.callback(backup.replace, current)
            incoming.replace(current)
            rollback.callback(current.replace, incoming)
        if records:
            save(out / DISCARD_FILE, records)
        rollback.pop_all()


def report_discards(broken, records):
    if not broken:
        return
    write_outputs(discarded='true')
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    for target, reason in broken.items():
        line = f"EXTRA_LOCAL_CHECKPOINT_DISCARDED {target} {reason} {records[target]['count']}"
        print(line, flush=True)
        if summary:
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n- {line}\n')


class RejectedRelease(ValueError):
    pass


class NoValidRelease(ValueError):
    pass


@contextmanager
def release_validation(source, classify):
    try:
        yield
    except (ValueError, LookupError, TypeError, AttributeError, zipfile.BadZipFile,
            FileNotFoundError) as exc:
        if not classify:
            raise
        if isinstance(exc, FileNotFoundError):
            assets = {'resume.zip', *(f'{target}.zip' for target in TARGETS)}
            if not exc.filename or Path(exc.filename).parent != source or Path(exc.filename).name not in assets:
                raise
        reason = str(exc)
        raise RejectedRelease(reason if reason in COLLECT_ERROR_CODES else 'RELEASE_VERIFY_FAILED') from None


def restore(out, source, tag, verify, summaries, *, classify_release=False):
    local_scores, sources, broken = local_progress(out)
    if source is None:
        if broken:
            raise ValueError('RESUME_SOURCE_INVALID')
        return sources
    with release_validation(source, classify_release):
        manifest = verify(source)  # Verify every advertised SHA and asset before changing a checkpoint.
        modern = 'resume' in manifest
        targets = (manifest['resume']['targets'] if modern else
                   [t for t, row in manifest['targets'].items() if 'file' in row])
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as directory:
        stage = Path(directory)
        with release_validation(source, classify_release):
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
                        if 'unreceived' not in expected:
                            for key in ('unreceived', 'unreceived_blank'):
                                expected[key] = staged[target][key]
                        expected.setdefault('catalog_checked', None)
                        expected.setdefault('catalog_observed_total', None)
                        expected.setdefault('catalog_new_ids', 0)
                        expected.setdefault('retry_pending', 0)
                        failed = expected['failed']
                        expected.setdefault('failed_reasons', {LEGACY_FAILURE_REASON: failed} if failed else {})
                    if staged[target] != expected:
                        raise ValueError('EXTRA_RESUME_STATE_INVALID')

        records = plan_discards(out, manifest, targets, broken) if broken else {}
        if broken:
            replacements = list(broken)
        else:
            replacements = [target for target in targets
                            if score(open_checkpoint(stage, target), target) > local_scores[target]]
        files = []
        for target in targets:
            if target not in broken:
                updates = merge_reviews(out, stage, target, target in replacements)
                if updates:
                    sources[target] = f'캐시 + Release {tag}'
                    files.extend(updates)
        install_checkpoints(out, stage, replacements + files, records)
        report_discards(broken, records)
        for target in replacements:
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
        try:
            return restore(out, source, tag, verify, summaries, classify_release=True)
        except RejectedRelease as exc:
            _, sources, broken = local_progress(out, validate_raw=True)
            if broken or not any(row['received'] for row in summaries(out).values()):
                raise NoValidRelease('RESUME_NO_VALID_RELEASE') from None
            (out / 'published.json').unlink(missing_ok=True)
            lines = (f'EXTRA_RELEASE_REJECTED {tag} {exc}', 'EXTRA_RESUME_LOCAL_ONLY')
            print(lines[0], flush=True)
            print(f'::warning::{lines[1]}', flush=True)
            if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
                with open(summary, 'a', encoding='utf-8') as stream:
                    stream.write('\n' + '\n'.join(f'- {line}' for line in lines) + '\n')
            write_outputs(resume_source='local')
            return sources

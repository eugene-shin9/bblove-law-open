"""재정경제부(구 기획재정부) 세법해석 사례 collector (mofe.go.kr, public HTML).

Source: https://mofe.go.kr/lw/intrprt/TaxLawIntrPrtCaseList.do (bbsId MOSFBBS_000000000237), a
public board of the ministry's own tax-law interpretation replies (저작권법 제24조의2 공공저작물).
No credential is involved. Pacing: one request per 1.5 s, one in flight, bounded by --seconds.

A completed daily walk supplies the newest-first rows for every run that day.
New and edited rows take priority over periodic checks of the four reply
sections. Only extracted text is retained.
"""
import argparse
from datetime import datetime, timedelta
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from bblove_law_all import now, save, scheduled_day_changed, stamp, today, write_step_output
from bblove_storage import strict_json
from mofe_pii_scan import PATTERNS, pii_text
from bblove_law_all import write_raw

SCHEMA = 1
POLICY = 'mofe-tax-interpretations-v1'
BASE = 'https://mofe.go.kr/lw/intrprt/'
BBS_ID = 'MOSFBBS_000000000237'
LIST_URL = BASE + 'TaxLawIntrPrtCaseList.do?bbsId=' + BBS_ID + '&menuNo=8120300&pageIndex={page}'
DETAIL_URL = BASE + 'TaxLawIntrPrtCaseView.do?bbsId=' + BBS_ID + '&searchNttId1={id}'
SECTIONS = ('질문요지', '사실관계', '회신', '관계법령')
ID_PATTERN = re.compile(r'MOSF_[0-9]{15}')
DOC_PATTERN = re.compile(r'[가-힣]+과-[0-9]{1,8}(?![\d‐‑–—−－~-]|[.,/·]\d)')
REASON_PATTERN = re.compile(r'[A-Z][A-Z0-9_]*')
MAX_PAGES = 300
MAX_BYTES = 4 * 1024 * 1024
USER_AGENT = 'BBLOVE-law-open/1.0 (+https://github.com/eugene-shin9/bblove-law-open)'


class Budget(RuntimeError):
    pass


class Client:
    """Serial, paced HTTP GET. HTTPS_PROXY from the environment is honoured by urllib."""
    def __init__(self, seconds=3300, interval=1.5, transport=None):
        self.deadline = time.monotonic() + max(30, min(seconds, 20000))
        self.interval = max(1.0, float(interval))
        self.transport = transport or self._fetch
        self.calls, self.last = 0, 0.0

    @staticmethod
    def _fetch(url, timeout):
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'text/html'})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise ValueError('MOFE_HTTP_STATUS')
            data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError('MOFE_RESPONSE_TOO_LARGE')
        return data

    def get(self, url, *, attempts=3):
        for attempt in range(attempts):
            wait = max(0.0, self.last + self.interval - time.monotonic())
            if time.monotonic() + wait + 35 >= self.deadline:
                raise Budget('COLLECTION_BUDGET_EXHAUSTED')
            time.sleep(wait)
            if scheduled_day_changed(now().date()):
                raise Budget('COLLECTION_BUDGET_EXHAUSTED')
            self.last = time.monotonic()
            self.calls += 1
            try:
                return self.transport(url, 30)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                if attempt + 1 == attempts:
                    raise ValueError('MOFE_REQUEST_FAILED') from None
                time.sleep(self.interval * (attempt + 2))


def clean(text):
    text = html.unescape(re.sub(r'<[^>]+>', ' ', text))
    return re.sub(r'[ \t\r\f\v\xa0]+', ' ', re.sub(r'\s*\n\s*', '\n', text)).strip()


def iso_date(value):
    digits = re.sub(r'\D', '', value or '')
    if len(digits) != 8:
        raise ValueError('MOFE_DATE_INVALID')
    try:
        datetime.strptime(digits, '%Y%m%d')
    except ValueError:
        raise ValueError('MOFE_DATE_INVALID') from None
    return digits[:4] + '.' + digits[4:6] + '.' + digits[6:] + '.'


def decode_response(raw):
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('MOFE_RESPONSE_ENCODING') from None


def reason_code(exc):
    return str(exc) if REASON_PATTERN.fullmatch(str(exc)) else 'MOFE_RESPONSE_INVALID'


def parse_list(raw):
    """Rows of ul.explnList only. The site's menu leaves some <li> unclosed, so nesting is not
    tracked: the list block is cut out by its own markers and each <li> inside it is read alone."""
    text = decode_response(raw)
    block = re.search(r'<ul class="[^"]*\bexplnList\b[^"]*"[^>]*>(.*?)</ul>', text, re.S)
    if not block:
        raise ValueError('MOFE_LIST_LAYOUT')
    rows = []
    for item in re.split(r'<li[\s>]', block[1])[1:]:
        anchor = re.search(r"<a[^>]*fn_egov_select\(\s*'(MOSF_[0-9]{15})'\s*\)[^>]*>(.*?)</a>", item, re.S)
        if not anchor:
            continue
        depart = re.search(r'<span class="depart[^"]*"[^>]*>(.*?)</span>', item, re.S)
        when = re.search(r'<span class="date[^"]*"[^>]*>(.*?)</span>', item, re.S)
        doc = DOC_PATTERN.search(clean(depart[1])) if depart else None
        date = re.search(r'\d{4}\.\s*\d{1,2}\.\s*\d{1,2}', clean(when[1])) if when else None
        title = clean(anchor[2])
        if not (doc and date and title):
            raise ValueError('MOFE_LIST_ROW_INVALID')
        rows.append(dict(id=anchor[1], title=title, doc=doc[0], date=iso_date(date[0])))
    if len({r['id'] for r in rows}) != len(rows):
        raise ValueError('MOFE_LIST_DUPLICATE')
    return rows


def parse_detail(raw):
    text = decode_response(raw)
    board = re.search(r'<div class="detailBoard"[^>]*>(.*)', text, re.S)
    if not board:
        raise ValueError('MOFE_DETAIL_LAYOUT')
    body = board[1]
    title = re.search(r'<h3[^>]*>(.*?)</h3>', body, re.S)
    doc = re.search(r'<span class="depart[^"]*"[^>]*>(.*?)</span>', body, re.S)
    date = re.search(r'<span class="date[^"]*"[^>]*>(.*?)</span>', body, re.S)
    sections = {}
    for name, content in re.findall(r'<h4 class="taxLawCase"[^>]*>\s*(.*?)\s*</h4>\s*<div class="editorCont taxLawCase"[^>]*>(.*?)</div>\s*(?=<h4 class="taxLawCase"|<div class="btn|<!--|</div>)', body, re.S):
        sections[clean(name)] = clean(content)
    if not title or not doc or not date or not set(SECTIONS) <= sections.keys():
        raise ValueError('MOFE_DETAIL_SECTIONS')
    doc_match = DOC_PATTERN.search(clean(doc[1]))
    date_match = re.search(r'\d{4}\.\s*\d{1,2}\.\s*\d{1,2}', clean(date[1]))
    if not doc_match or not date_match:
        raise ValueError('MOFE_DETAIL_HEADER')
    return dict(title=clean(title[1]), doc=doc_match[0], date=iso_date(date_match[0]),
                sec={k: sections[k] for k in SECTIONS})


def review_received(client, out, manifest, stop):
    day = datetime.fromisoformat(manifest['date']).date()
    state = manifest['review']
    queue = []
    for entry in manifest['documents']:
        checked = entry.get('checked_on') or entry.get('collected_at') or '0001-01-01'
        when = datetime.fromisoformat(checked).date()
        if entry.get('reused') and not entry.get('missing_since') and (day - when).days >= 28:
            queue.append((when, entry['id'], entry))
    remaining = len(queue)
    for _, sid, entry in sorted(queue):
        if state['used'] >= 250 or state['streak'] >= 10 or (stop and stop()):
            break
        reason = None
        try:
            url = DETAIL_URL.format(id=sid)
            raw = client.get(url, attempts=1) if isinstance(client, Client) else client.get(url)
            detail = parse_detail(raw)
            target = out / entry['path']
            old = strict_json(target.read_bytes())
            new = dict(id=sid, **detail)
            if detail['doc'] != entry['doc'] or detail['date'] != entry['date']:
                reason = 'MOFE_LIST_DETAIL_MISMATCH'
            elif any(pattern.search(pii_text(value)) for value in (detail['title'], *detail['sec'].values())
                     for pattern in PATTERNS.values()):
                reason = 'PRIVACY'
            elif any(old['sec'][k].strip() and not new['sec'][k].strip() for k in SECTIONS):
                reason = 'BODY_LOSS'
            elif old != new:
                payload = json.dumps(new, ensure_ascii=False, indent=1).encode()
                write_raw(target, payload)
                entry.update(sha256=hashlib.sha256(payload).hexdigest(), collected_at=stamp(), reused=False)
                state['changed'] += 1
        except Budget:
            break
        except (ValueError, OSError) as exc:
            reason = reason_code(exc)
        entry['checked_on'] = manifest['date']
        state['used'] += 1
        state['calls'] += 1
        state['streak'] = state['streak'] + 1 if reason else 0
        if reason:
            failures = state['failures']
            failures[reason] = failures.get(reason, 0) + 1
        remaining -= 1
        # A checkpoint saved mid-review still needs final request accounting.
        save(out / 'manifest.json', dict(manifest, status='INCOMPLETE', requests=client.calls))
    if dest := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(dest, 'a') as stream:
            print('mofe review', state['calls'], 'changed', state['changed'],
                  'failures', state['failures'], 'remaining', remaining, file=stream)
            if state['calls'] >= 50 and state['changed'] * 5 > state['calls']:
                print('mofe REVIEW_HIGH_CHANGE', file=stream)


def collect(client, out, date, full=False, stop=None):
    out = Path(out)
    manifest_path = out / 'manifest.json'
    previous = strict_json(manifest_path.read_bytes()) if manifest_path.exists() else {}
    prior = {e['id']: e for e in previous.get('documents', [])}
    excluded = {e['id']: e for e in previous.get('excluded', [])}
    removed = {e['id']: e for e in previous.get('removed', [])}
    day = datetime.fromisoformat(date).date()
    week = (day - timedelta(days=day.weekday())).isoformat()
    state = previous.get('review', {})
    if state.get('day') != date:
        state = dict(day=date, week=week, used=state['used'] if state.get('week') == week else 0,
                     calls=0, changed=0, failures={}, streak=0)
    old = {e['id']: e for e in previous.get('documents', []) if e.get('status') == 'SUCCESS'}
    manifest = dict(schema=SCHEMA, policy=POLICY, date=date, status='INCOMPLETE', started_at=stamp(),
                    source=LIST_URL.split('?')[0], documents=[], pages=0, requests=0, mode='full', review=state)
    if 'pending_loss' in previous:
        manifest['pending_loss'] = previous['pending_loss']
    previous_size = 0
    seen, listed = set(), []
    try:
        if previous.get('walked_on') == date:
            listed = previous['listing']
            seen = {r['id'] for r in listed}
            manifest['pages'] = previous['pages']
        else:
            for page in range(1, MAX_PAGES + 1):
                rows = parse_list(client.get(LIST_URL.format(page=page)))
                manifest['pages'] = page
                if not rows:
                    if page == 1:
                        raise ValueError('MOFE_LIST_EMPTY')  # the newest page always has rows
                    rows = parse_list(client.get(LIST_URL.format(page=page)))
                    if not rows:
                        if previous_size == 10 and parse_list(client.get(LIST_URL.format(page=page + 1))):
                            raise ValueError('MOFE_LIST_GAP')
                        break
                previous_size = len(rows)
                fresh = [r for r in rows if r['id'] not in seen]
                seen.update(r['id'] for r in rows)
                listed.extend(fresh)
                if not fresh:
                    raise ValueError('MOFE_LIST_DUPLICATE')
                if stop and stop():
                    raise Budget('COLLECTION_BUDGET_EXHAUSTED')
            else:
                raise ValueError('MOFE_PAGE_LIMIT')
        manifest.update(walked_on=date, listing=listed)
        for sid in seen:
            removed.pop(sid, None)
        for sid, item in (prior | excluded).items():
            if sid in seen:
                item.pop('missing_since', None)
                continue
            since = item.setdefault('missing_since', date)
            if since < date:
                removed[sid] = dict(id=sid, missing_since=since)
                excluded.pop(sid, None)
                prior.pop(sid, None)
            elif sid not in excluded:
                manifest['documents'].append(item)
        for row in listed:
            item = excluded.get(row['id'])
            if item and datetime.fromisoformat(date).isocalendar()[:2] == datetime.fromisoformat(item['failed_on'][-1]).isocalendar()[:2]:
                continue
            entry = dict(id=row['id'], title=row['title'], doc=row['doc'], date=row['date'], row=row,
                         status='PENDING', path=f"raw/{row['id']}.json")
            failures = (item or prior.get(row['id'], {})).get('failed_on', [])
            cached = old.get(row['id'])
            target = out / entry['path']
            if cached and cached.get('row') == row and target.exists() \
                    and hashlib.sha256(target.read_bytes()).hexdigest() == cached.get('sha256'):
                entry['checked_on'] = cached.get('checked_on')
                entry.update(status='SUCCESS', sha256=cached['sha256'], collected_at=cached.get('collected_at'), reused=True)
                manifest['documents'].append(entry)
                continue
            try:
                detail = parse_detail(client.get(DETAIL_URL.format(id=row['id'])))
                if detail['doc'] != row['doc'] or detail['date'] != row['date']:
                    raise ValueError('MOFE_LIST_DETAIL_MISMATCH')
                payload = json.dumps(dict(id=row['id'], **detail), ensure_ascii=False, indent=1).encode('utf-8')
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                entry.update(status='SUCCESS', sha256=hashlib.sha256(payload).hexdigest(), collected_at=stamp(), checked_on=date, reused=False)
                excluded.pop(row['id'], None)
            except Budget:
                if item:
                    raise
                entry.update(status='PENDING', failed_on=failures, reason='COLLECTION_BUDGET_EXHAUSTED')
                manifest['documents'].append(entry)
                raise
            except ValueError as exc:
                entry.update(status='FAILED', reason=reason_code(exc))
                entry['failed_on'] = sorted(set(failures) | {date})
                if len(entry['failed_on']) >= 3:
                    excluded[row['id']] = entry
                    print(f"::warning::MOFE_DETAIL_EXCLUDED {row['id']}")
                    continue
            manifest['documents'].append(entry)
        manifest['status'] = 'COMPLETE' if all(e['status'] == 'SUCCESS' for e in manifest['documents']) \
            and manifest['documents'] else 'PARTIAL'
    except Budget:
        manifest['status'] = 'INCOMPLETE'
        manifest['stop_reason'] = 'COLLECTION_BUDGET_EXHAUSTED'
        # Entries not reached this run stay reusable next run.
        reached = {e['id'] for e in manifest['documents']}
        manifest['documents'].extend(e for i, e in prior.items() if i not in reached and i not in excluded)
        manifest['documents'].extend(dict(id=r['id'], row=r, status='PENDING') for r in listed
                                     if r['id'] not in prior and r['id'] not in reached and r['id'] not in excluded)
    except ValueError as exc:
        manifest['status'] = 'FAILED'
        manifest['stop_reason'] = reason_code(exc)
        manifest['documents'] = previous.get('documents', [])
    manifest['excluded'] = list(excluded.values())
    manifest['removed'] = sorted(removed.values(), key=lambda e: e['id'])
    if manifest['status'] == 'COMPLETE':
        review_received(client, out, manifest, stop)
    for entry in manifest['documents'] + manifest['excluded']:
        if 'reason' in entry and not REASON_PATTERN.fullmatch(entry['reason']):
            entry['reason'] = 'MOFE_DETAIL_FAILED'
    manifest['requests'] = client.calls
    manifest['status_counts'] = {s: sum(e['status'] == s for e in manifest['documents']) for s in ('SUCCESS', 'FAILED', 'PENDING')}
    manifest['finished_at'] = stamp()
    save(manifest_path, manifest)
    return manifest['status'] == 'COMPLETE'


def export(out, dest):
    """One JSON file of every SUCCESS document; verifies each cached file against its manifest hash.
    The public manifest names every excluded document by id, reason and failed days only."""
    out = Path(out)
    manifest = strict_json((out / 'manifest.json').read_bytes())
    if manifest.get('schema') != SCHEMA or manifest.get('status') != 'COMPLETE':
        raise ValueError('MOFE_MANIFEST_NOT_COMPLETE')
    items = []
    for entry in sorted(manifest['documents'], key=lambda e: e['id']):
        raw = (out / entry['path']).read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry['sha256']:
            raise ValueError('MOFE_CACHE_HASH_MISMATCH')
        detail = strict_json(raw)
        if detail['id'] != entry['id'] or set(detail['sec']) != set(SECTIONS):
            raise ValueError('MOFE_CACHE_INVALID')
        items.append(dict(id=detail['id'], title=detail['title'], doc=detail['doc'], date=detail['date'],
                          sec=detail['sec'], url=DETAIL_URL.format(id=detail['id'])))
    payload = dict(source=manifest['source'], policy=POLICY, collected_at=manifest['finished_at'],
                   collection_date=manifest['date'], count=len(items), items=items)
    # A decode error quotes response bytes, so only fixed reason codes are published.
    excluded = [dict(id=e['id'], reason=e['reason'] if REASON_PATTERN.fullmatch(e['reason']) else 'MOFE_DETAIL_FAILED',
                     failed_on=e['failed_on']) for e in sorted(manifest.get('excluded', []), key=lambda e: e['id'])]
    payload.update(excluded=excluded, removed=manifest.get('removed', []))
    manifest.pop('listing', None)
    manifest.pop('review', None)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / 'mofe-export.json').write_text(json.dumps(payload, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    (dest / 'mofe-manifest.json').write_text(json.dumps(
        manifest | {'documents': len(manifest['documents']), 'excluded': excluded},
        ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return len(items)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=('collect', 'export'))
    ap.add_argument('--out', type=Path, default=Path('auto/mofe'))
    ap.add_argument('--dest', type=Path, default=Path('release'))
    ap.add_argument('--seconds', type=int, default=3300)
    ap.add_argument('--full', action='store_true')
    ap.add_argument('--partial-ok', action='store_true')
    args = ap.parse_args()
    if args.command == 'export':
        print(f'MOFE_EXPORT_DOCUMENTS={export(args.out, args.dest)}')
        return 0
    complete = collect(Client(seconds=args.seconds), args.out, today(), full=args.full)
    write_step_output(complete)
    manifest = strict_json((args.out / 'manifest.json').read_bytes())
    print(f"MOFE_COLLECT status={manifest['status']} documents={len(manifest['documents'])} "
          f"counts={manifest['status_counts']} pages={manifest['pages']} requests={manifest['requests']}")
    if complete:
        return 0
    return 0 if args.partial_ok and manifest.get('stop_reason') == 'COLLECTION_BUDGET_EXHAUSTED' else 1


if __name__ == '__main__':
    raise SystemExit(main())

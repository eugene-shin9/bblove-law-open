"""Verify summary cache, build resumable SQL day batches, optionally load D1.

No API calls unless --load is explicitly supplied. Database identifiers are
non-secret CLI/config inputs. Authentication is inherited by Wrangler via env.
"""
import argparse
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from bblove_law_all import save
from bblove_precedent_collect import SCHEMA, TARGETS, DEFAULT_TARGETS, validated, verify_cache
from bblove_precedent_scope import tax_reasons
from bblove_storage import digest, strict_json

DATABASE_NAME = 'bblove-precedents'
DAILY_LIMIT = 85_000
REMOTE_ID_PAGE_SIZE = 5_000
CALIBRATION_DOCUMENTS = 2_000
SCHEMA_RESERVE = 512
WRITE_CHUNK_DOCUMENTS = 250
DB_LIMIT = 500_000_000
COLUMNS = {
    'precedents': ('id', 'case_no', 'court', 'date', 'title', 'issues', 'holding', 'refs', 'url'),
    'interpretations': ('id', 'number', 'title', 'date', 'question', 'answer', 'laws', 'url'),
    'tribunal_decisions': ('id', 'number', 'date', 'decision_type', 'tax_type', 'title', 'summary', 'laws', 'url'),
}
COLUMNS['committee_decisions'] = ('source', 'id', 'case_no', 'committee', 'agency', 'decided', 'disposed', 'title', 'holding', 'order', 'claim', 'type_name', 'type_code', 'official_url')
SEARCH = {'committee_decisions': ('title', 'holding', 'order'), 'precedents': ('title', 'issues', 'holding', 'refs'),
          'interpretations': ('title', 'question', 'answer', 'laws'),
          'tribunal_decisions': ('title', 'summary', 'laws', 'decision_type', 'tax_type')}
TABLES = {'decc': 'committee_decisions', 'prec': 'precedents', 'ntsCgmExpc': 'interpretations', 'ttSpecialDecc': 'tribunal_decisions'}
TARGETS_BY_TABLE = {table: target for target, table in TABLES.items()}


def schema(tokenizer='trigram'):
    if tokenizer not in ('trigram', 'unicode61'):
        raise ValueError('TOKENIZER_INVALID')
    result = []
    for table, columns in COLUMNS.items():
        definitions = ','.join(('\"order\"' if c == 'order' else c) + (' TEXT PRIMARY KEY' if c == 'id' else ' TEXT' if c == 'disposed' else ' TEXT NOT NULL') for c in columns)
        result.append(f'CREATE TABLE IF NOT EXISTS {table} ({definitions});')
        fields = ','.join(('\"order\"' if c == 'order' else c) for c in SEARCH[table])
        result.append(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table}_fts USING fts5({fields}, content='{table}', content_rowid='rowid', tokenize='{tokenizer}');")
        result.append(f'CREATE TRIGGER IF NOT EXISTS {table}_ai AFTER INSERT ON {table} BEGIN '
                      f'INSERT INTO {table}_fts(rowid,{fields}) VALUES(new.rowid,'
                      + ','.join('new.' + ('\"order\"' if c == 'order' else c) for c in SEARCH[table]) + '); END;')
    return '\n'.join(result) + '\n'


# Lookup-key indexes (verify_citations, get_precedent by case number). Each expression must stay
# byte-for-byte equal to d1KeyExpr() in mcp/src/index.js or SQLite ignores the index and scans the
# table (D1 bills every row read). Kept out of schema() so the schema fingerprint and the 재정경제부
# loader's SCHEMA_NOT_READY check are unchanged; remote_load builds them one table at a time under
# their own reservations. The index name carries a hash of its expression, so changing the
# expression builds a new index and drops the old one instead of silently keeping a stale index.
KEY_SYMBOLS = (' ', '-', '.', '_', '/', '·', 'ㆍ', '‐', '‑', '–', '—', '[', ']', '(', ')', '>')
KEY_COLUMNS = {'committee_decisions': 'case_no', 'interpretations': 'number',
               'tribunal_decisions': 'number', 'precedents': 'case_no'}
# Cloudflare D1: building an index writes one row per indexed row. 10% margin plus SCHEMA_RESERVE.
INDEX_WRITE_FACTOR = Fraction(11, 10)


def key_expr(table):
    column = KEY_COLUMNS[table]
    # precedents only: a leading branch label ('(춘천)2011누414', ~180 rows) is dropped first; then, for
    # every table, a trailing '(2020.1.1)' / '(병합)'. Other tables keep their expression (and index):
    # rebuilding the 심판례 index (~14만 rows) would not fit one day's write limit.
    base = (f"CASE WHEN substr({column},1,1)='(' AND instr({column},')')>0 THEN substr({column},instr({column},')')+1) ELSE {column} END"
            if table == 'precedents' else column)
    field = f"CASE WHEN instr({base},'(')>0 THEN substr({base},1,instr({base},'(')-1) ELSE {base} END"
    for symbol in KEY_SYMBOLS:
        field = f"replace({field},'{symbol}','')"
    for code in (9, 10):
        field = f"replace({field},char({code}),'')"
    if table == 'interpretations':
        field = f"replace({field},'기획재정부','재정경제부')"
    return field


# Write calibration depends on how many key indexes each insert maintains (one per table), not on the
# exact key expression. Receipts measured under an earlier expression with the same layout stay valid.
INDEX_LAYOUT = digest(json.dumps(sorted(KEY_COLUMNS)).encode('utf-8'))
# index_sql() before #193 (2026-11-08: precedents key also drops a leading '(지원)'): same one-index layout.
EQUIVALENT_INDEX_SHA256 = {'715da9ec65c14b1bf68afcb21c93727bee3e2b6f11a9407228a18e2b5119404b'}


def same_index_layout(sample):
    if 'index_layout' in sample:
        return sample['index_layout'] == INDEX_LAYOUT
    return sample.get('index_sha256') in EQUIVALENT_INDEX_SHA256 | {digest(index_sql().encode('utf-8'))}


def index_name(table):
    return f"{table}_key_{digest(key_expr(table).encode('utf-8'))[:8]}"


def index_sql(table=None):
    return ''.join(f'CREATE INDEX IF NOT EXISTS {index_name(t)} ON {t}({key_expr(t)});\n'
                   for t in ([table] if table else KEY_COLUMNS))


def index_cost(rows):
    return math.ceil(rows * INDEX_WRITE_FACTOR) + SCHEMA_RESERVE


# Row counts for /health: the Worker must not COUNT(*) (a full read per request), so the loader,
# which already holds the authoritative remote ID inventory, stores them in a 4-row table.
COUNTS_SQL = 'CREATE TABLE IF NOT EXISTS table_counts (tbl TEXT PRIMARY KEY, n INTEGER NOT NULL, counted TEXT NOT NULL);\n'
COUNTS_RESERVE = 64


def record_counts(state, state_file, out, loaded, day, write, tables=None):
    # tables (TASK-CC-056): a database holding only some tables records only those rows.
    counts = {t: len(loaded.get(t, [])) for t in (tables or COLUMNS)}
    if state.get('table_counts', {}).get('n') == counts:
        return  # unchanged: no write (the stored day is the last change)
    path = out / 'counts.sql'
    path.write_text(COUNTS_SQL + ''.join(f'INSERT OR REPLACE INTO table_counts (tbl, n, counted) VALUES '
                                         f'({literal(t)}, {n}, {literal(day)});\n' for t, n in counts.items()),
                    encoding='utf-8')
    if write(path, COUNTS_RESERVE):
        state['table_counts'] = dict(n=counts, day=day)
        save(state_file, state)


def literal(value):
    if value is None:
        return 'NULL'
    if '\x00' in value:
        raise ValueError('SQL_NUL_INVALID')
    return "'" + value.replace("'", "''") + "'"


def insert_sql(table, row):
    return f'INSERT OR IGNORE INTO {table} (' + ','.join(('\"order\"' if c == 'order' else c) for c in COLUMNS[table]) + ') VALUES (' + ','.join(literal(row[c]) for c in COLUMNS[table]) + ');\n'


def write_bound(table, row):
    """Conservative admission units, including FTS shadow rows and split reserve.

    A trigram can add <= 3 postings per character across boundaries. Reserve
    eight units per indexed code point, plus 64 for base/PK/shadow B-tree work.
    This deliberately overestimates the local total_changes measurement. It is
    a planning bound, not a claim about undocumented remote D1 billing internals.
    Remote rows_written is also checked; any bound breach stops further writes.
    """
    return 64 + 8 * sum(len(row[c]) for c in SEARCH[table])


def budget_model(state, day, table=None):
    """Only successful REMOTE document receipts from earlier UTC dates qualify.

    SQLite total_changes, today's receipts, schema writes, different databases
    and different FTS schemas cannot calibrate the next admission window.
    """
    fingerprint = digest(schema().encode('utf-8'))
    samples = []
    for sample in state.get('measurements', []):
        if table == 'committee_decisions':
            if sample.get('table') != table:
                continue
        elif sample.get('table') == 'committee_decisions' or (sample.get('scope') == 'committee' and 'table' not in sample):
            continue
        elif sample.get('scope') == 'mofe':
            continue  # 재정경제부 rows (scripts/mofe_interpretations.py) calibrate only their own loader
        if (sample.get('source') != 'remote_meta.rows_written' or sample.get('day', day) >= day
                or sample.get('database_id') != state.get('database_id')
                or sample.get('schema_sha256') != fingerprint
                # Each key index adds a write per document: receipts from fewer indexes under-measure.
                # While a changed index and its predecessor coexist (one run) an insert writes one more
                # row; the 1.5 multiplier and the per-batch remote rows_written check cover that run.
                or not same_index_layout(sample)):
            continue
        if (type(sample.get('documents')) is not int or sample['documents'] <= 0
                or type(sample.get('rows_written')) is not int or sample['rows_written'] <= 0
                or not re.fullmatch(r'[0-9a-f]{64}', sample.get('sql_sha256', ''))):
            raise ValueError('REMOTE_MEASUREMENT_INVALID')
        samples.append(sample)
    if not samples:
        return {'mode': 'conservative', 'formula': '64 + 8 * indexed_characters'}
    documents = sum(s['documents'] for s in samples)
    writes = sum(s['rows_written'] for s in samples)
    return dict(mode='measured', source='remote_meta.rows_written', documents=documents,
                rows_written=writes, rows_per_document=writes / documents,
                multiplier=1.5, samples=len(samples), measured_through=max(s['day'] for s in samples),
                schema_sha256=fingerprint,
                evidence_sha256=digest(json.dumps(samples, sort_keys=True).encode('utf-8')),
                **({'table': table} if table else {}))


def reservation_cost(table, row, model=None):
    if (table == 'committee_decisions' and (model or {}).get('table') != table) or not model or model['mode'] == 'conservative':
        return Fraction(write_bound(table, row))
    if model['mode'] != 'measured' or model['documents'] <= 0 or model['rows_written'] <= 0:
        raise ValueError('BUDGET_MODEL_INVALID')
    # Keep 13.5 exact for a measured rate of 9; round once per SQL chunk.
    return Fraction(model['rows_written'] * 3, model['documents'] * 2)


def selected_tables(tables):
    """None keeps every table (the single-database layout); otherwise a non-empty subset of COLUMNS."""
    if tables is None:
        return None
    tables = tuple(tables)
    if not tables or any(t not in COLUMNS for t in tables) or len(set(tables)) != len(tables):
        raise ValueError('TABLES_INVALID')
    return tables


def load_rows(source, scope='all', committee_source=None, tables=None):
    if scope not in ('tax', 'all', 'committee'):
        raise ValueError('SCOPE_INVALID')
    tables = selected_tables(tables)
    manifest = strict_json((source / 'manifest.json').read_bytes())
    if manifest.get('schema') != SCHEMA:
        raise ValueError('MANIFEST_SCHEMA_INVALID')
    verify_cache(source, manifest)
    rows, failures, excluded, skipped = [], [], 0, 0
    for entry in sorted(manifest['documents'], key=lambda e: e['target'] == 'decc'):
        if entry['target'] == 'decc' and scope != 'committee':
            excluded += 1
            continue
        if entry['status'] == 'SKIPPED':
            skipped += 1  # source not collected by design (e.g. rows without case numbers)
            continue
        if entry['status'] != 'SUCCESS':
            failures.append({'target': entry['target'], 'id': entry['id'], 'reason': entry.get('reason', 'PENDING')})
            continue
        detail = strict_json((source / entry['path']).read_bytes())
        row = validated(entry['row'], detail, entry['target'], entry['kind'])
        if (scope == 'tax' and entry['target'] == 'prec'
                and not (tax_reasons(row, entry['row']) or tax_reasons(row, detail))):
            excluded += 1
            continue
        rows.append((TABLES[entry['target']], row))
    if committee_source is not None and (tables is None or 'committee_decisions' in tables):
        from bblove_committee_release import verify
        rows.extend(('committee_decisions', r) for r in verify(committee_source))
    if tables is not None:
        # Tables another database holds are neither planned, estimated nor reported as failures here.
        rows = [(t, r) for t, r in rows if t in tables]
        failures = [f for f in failures if TABLES[f['target']] in tables]
    manifest['scope_selection'] = dict(scope=scope, excluded_documents=excluded, skipped_sources=skipped, rule='tax-v2')
    return manifest, rows, failures


def build(source, out, loaded=None, tokenizer='trigram', daily_limit=DAILY_LIMIT,
          model=None, scope='all', max_batch_documents=None, committee_source=None, committee_model=None,
          tables=None, day_cap=DAILY_LIMIT, *, verified=None):
    # day_cap (TASK-CC-056): the bulk-load switch passes a larger per-database day; DAILY_LIMIT stays the default.
    if not 1 <= daily_limit <= day_cap:
        raise ValueError('DAILY_LIMIT_INVALID')
    if max_batch_documents is not None and max_batch_documents < 1:
        raise ValueError('BATCH_DOCUMENT_LIMIT_INVALID')
    tables = selected_tables(tables)
    if verified is None:
        verified = load_rows(source, scope, committee_source, tables)
    manifest, rows, input_failures = verified
    # Planning may add size failures. Keep the verified rows and manifest read-only.
    failures = list(input_failures)
    loaded = {table: set(ids) for table, ids in (loaded or {}).items()}
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob('batch-*.sql'):
        old.unlink()
    (out / 'schema.sql').write_text(schema(tokenizer), encoding='utf-8')
    batch, units, batches, selected, skipped = [], Fraction(0), [], [], 0
    day, day_units, stopped = 1, 0, None
    def flush():
        nonlocal batch, units
        if not batch:
            return
        name = f'batch-{len(batches)+1:05d}.sql'
        raw = ''.join(insert_sql(t, r) for t, r in batch).encode('utf-8')
        (out / name).write_bytes(raw)
        batches.append(dict(path=name, sha256=digest(raw), documents=len(batch), write_units=math.ceil(units), day=day,
                            ids={t: [r['id'] for table, r in batch if table == t] for t in (tables or COLUMNS)}))
        batch, units = [], Fraction(0)
    for table, row in rows:
        if row['id'] in loaded.get(table, []):
            skipped += 1
            continue
        is_committee = table == 'committee_decisions'
        cost = reservation_cost(table, row, committee_model if is_committee else model)
        if cost > DAILY_LIMIT or len(insert_sql(table, row).encode('utf-8')) > 90_000:
            # Never fits one day's window or one statement: skip it (not truncated) and list it in the
            # report; progress() counts it. Re-checked on every build under the budget model in use.
            failures.append({'target': TARGETS_BY_TABLE[table], 'id': row['id'], 'reason': 'ROW_TOO_LARGE'})
            continue
        if stopped or cost > daily_limit:
            # Fits a full day but not what is left of today: keep today's batches and plan nothing more;
            # later rows still get the size check above. The next day resumes from this document.
            stopped = stopped or {'target': TARGETS_BY_TABLE[table], 'id': row['id'], 'reason': 'REMAINING_BUDGET'}
            continue
        if batch and (batch[-1][0] == 'committee_decisions') != is_committee:
            flush()
        # Sum rounded chunk reservations within each day, so fractional rows
        # cannot accumulate past the daily cap at chunk boundaries.
        extra = math.ceil(units + cost) - math.ceil(units)
        chunk_full = max_batch_documents is not None and len(batch) >= max_batch_documents
        if chunk_full:
            flush()
            extra = math.ceil(cost)
        if day_units + extra > daily_limit:
            flush()
            day, day_units, extra = day + 1, 0, math.ceil(cost)
        batch.append((table, row))
        selected.append((table, row))
        units += cost
        day_units += extra
    flush()
    # Materialize the exact schema/index for a reproducible size estimate.
    db = sqlite3.connect(':memory:')
    db.executescript(schema(tokenizer))
    changes = db.total_changes
    for table, row in rows:
        db.execute(insert_sql(table, row))
    changes = db.total_changes - changes
    size = db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
    db.close()
    if size > DB_LIMIT:
        raise ValueError('DATABASE_EXCEEDS_FREE_LIMIT')
    report = dict(tokenizer=tokenizer, total_documents=len(rows), pending_or_failed=failures,
                  skipped_ids=skipped, selected_documents=len(selected), batches=batches, stopped_for_budget=stopped,
                  estimated_days=batches[-1]['day'] if batches else 0, local_database_bytes=size,
                  scope_selection=manifest['scope_selection'], budget_model=model or {'mode': 'conservative'},
                  daily_limit=daily_limit, local_total_changes=changes, schema_write_reserve=SCHEMA_RESERVE,
                  # Old two-target snapshots remain buildable; missing tribunal
                  # catalogs are unknown, never reported as a measured zero.
                  catalog_totals={t: manifest['catalogs'].get(t, {}).get('total') for t in (TARGETS if scope == 'committee' else DEFAULT_TARGETS)},
                  status='READY' if not failures else 'PARTIAL_WITH_FAILURES')
    if tables is not None:
        report['tables'] = list(tables)
        report['catalog_totals'] = {t: n for t, n in report['catalog_totals'].items() if TABLES[t] in tables}
        if committee_source is not None and 'committee_decisions' in tables:
            # The committee projection is verified whole: its row count is the exact total.
            report['catalog_totals']['decc'] = sum(t == 'committee_decisions' for t, _ in rows)
    save(out / 'build-report.json', report)
    return report


def wrangler_output(command, as_json=True):
    """Suppress raw CLI stderr/stdout on failure: it may contain request URLs."""
    try:
        proc = subprocess.run(command + (['--json'] if as_json else []), capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise ValueError('WRANGLER_EXECUTE_TIMEOUT') from None
    if proc.returncode:
        raise ValueError('WRANGLER_EXECUTE_FAILED')
    if not as_json:
        return None  # d1 create has no --json flag; never parse/log human output.
    decoder = json.JSONDecoder()
    for start in re.finditer(r'[\[{]', proc.stdout):
        try:
            result, end = decoder.raw_decode(proc.stdout, start.start())
        except ValueError:
            continue
        if not proc.stdout[end:].strip():
            return result
    raise ValueError('WRANGLER_RESPONSE_INVALID')


def wrangler_json(command):
    result = wrangler_output(command)
    if not isinstance(result, list) or not result or any(not x.get('success') for x in result):
        raise ValueError('WRANGLER_RESPONSE_FAILED')
    return result


def utc_day():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def remote_load(source, out, state_file, config, database, wrangler, execute=wrangler_json,
                day=None, clock=None, scope='all', committee_source=None, tables=None,
                daily_limit=DAILY_LIMIT, used_elsewhere=0, deadline=None, monotonic=time.monotonic,
                receipt_name='d1-loaded.json'):
    """One serialized loader, one UTC ledger shared across workflow runs.

    Reserve admission units BEFORE each remote write. A crash or unknown result
    consumes the reservation. Rebuild from remote IDs on every run, so a previous
    partial import is safe and cache eviction cannot duplicate document writes.

    TASK-CC-056 (all optional; the defaults keep the single-database behaviour): `tables` limits
    planning, remote ID reads, key indexes and table_counts to the tables this database holds;
    `daily_limit` is this database's day (bulk-load switch) and `used_elsewhere` the rows another
    ledger sharing the same day already used; `deadline` (a `monotonic()` value) ends the run
    normally between batches; `receipt_name` keeps each database's receipt in its own file.
    """
    clock = clock or utc_day
    day = day or clock()
    tables = selected_tables(tables)
    if (type(daily_limit) is not int or daily_limit < 1 or type(used_elsewhere) is not int or used_elsewhere < 0
            or not re.fullmatch(r'[a-z0-9-]+\.json', receipt_name)):
        raise ValueError('LOAD_LIMIT_INVALID')
    cap = daily_limit - used_elsewhere
    # Verify all local input before any remote mutation.
    verified = load_rows(source, scope, committee_source, tables)
    state = strict_json(state_file.read_bytes()) if state_file.exists() else {'days': {}}
    ledger = state['days'].setdefault(day, {'reserved': 0, 'rows_written': 0})
    model = ledger.setdefault('budget_model', budget_model(state, day))
    fingerprint = digest(schema().encode('utf-8'))
    if model['mode'] == 'measured' and model.get('schema_sha256') != fingerprint:
        # An existing UTC reservation is never refunded on schema expansion.
        model = ledger['budget_model'] = {'mode': 'conservative', 'formula': '64 + 8 * indexed_characters'}
    committee_model = ledger.setdefault('committee_budget_model', budget_model(state, day, 'committee_decisions')) if committee_source is not None else None
    if committee_model and committee_model.get('schema_sha256', fingerprint) != fingerprint:
        committee_model = ledger['committee_budget_model'] = {'mode': 'conservative'}
    ledger.setdefault('documents_written', 0)
    if ledger.get('halted') or max(ledger['reserved'], ledger['rows_written']) >= cap:
        return state
    def past_deadline():
        # Only with a deadline (bulk switch): the end of the run or of the UTC day stops normally.
        return deadline is not None and (monotonic() >= deadline or clock() != day)
    if past_deadline():
        state.setdefault('last_build', {})['stopped_for_deadline'] = 'DEADLINE'
        save(state_file, state)
        return state
    base = [wrangler, 'd1', 'execute', database, '--remote', '--config', str(config)]
    observed_size = [None]
    def reserve(cost):
        if day != clock():
            raise ValueError('UTC_WRITE_WINDOW_CHANGED')
        if max(ledger['reserved'], ledger['rows_written']) + cost > cap:
            return False
        ledger['reserved'] = max(ledger['reserved'], ledger['rows_written']) + cost
        save(state_file, state)
        return True
    def write(path, cost, batch=None):
        if not reserve(cost):
            return False
        result = execute(base + ['--file', str(path)])
        if any(type(x.get('meta', {}).get('rows_written')) is not int or x['meta']['rows_written'] < 0 for x in result):
            raise ValueError('REMOTE_WRITE_RECEIPT_MISSING')
        observed = sum(x['meta']['rows_written'] for x in result)
        ledger['rows_written'] += observed
        # The receipt's own database size, when D1 reports it, replaces the 16x running estimate.
        observed_size[0] = result[-1].get('meta', {}).get('size_after') if result else None
        if batch:
            is_committee = bool(batch['ids'].get('committee_decisions'))
            counter = 'committee_documents_written' if is_committee else 'documents_written'
            ledger[counter] = ledger.get(counter, 0) + batch['documents']
            state.setdefault('measurements', []).append(dict(
                source='remote_meta.rows_written', day=day, documents=batch['documents'], rows_written=observed,
                database_id=state.get('database_id'), schema_sha256=digest(schema().encode('utf-8')),
                index_sha256=digest(index_sql().encode('utf-8')),
                index_layout=INDEX_LAYOUT,
                sql_sha256=batch['sha256'], reserved=cost, scope=scope,
                table='committee_decisions' if is_committee else 'summary'))
        save(state_file, state)
        if observed > cost:
            ledger['halted'] = 'REMOTE_WRITE_BOUND_EXCEEDED'
            ledger['reserved'] = max(ledger['reserved'], ledger['rows_written'])
            save(state_file, state)
            raise ValueError('REMOTE_WRITE_BOUND_EXCEEDED')
        return True
    out.mkdir(parents=True, exist_ok=True)
    (out / 'schema.sql').write_text(schema(), encoding='utf-8')
    if not state.get('schema_ready') or state.get('schema_sha256') != fingerprint:
        if not write(out / 'schema.sql', SCHEMA_RESERVE):
            return state
        state['schema_ready'] = True
        state['schema_sha256'] = fingerprint
        save(state_file, state)
    loaded = {}
    for table in (tables or COLUMNS):
        def read_page(after, limit):
            query = f'SELECT id FROM {table} WHERE id > {literal(after)} ORDER BY id LIMIT {limit};'
            return execute(base + ['--command', query])

        ids, cursor = [], ''
        while True:
            results = read_page(cursor, REMOTE_ID_PAGE_SIZE)
            page = [str(r['id']) for block in results for r in block['results']]
            # DRF ids are numeric; the 재정경제부 loader (scripts/mofe_interpretations.py) shares `interpretations` under mofe-<nttId>.
            if any(not re.fullmatch(r'[0-9]+|mofe-[0-9]{1,12}', i) for i in page) or (page and page[-1] <= cursor):
                raise ValueError('REMOTE_ID_PAGE_INVALID')
            ids.extend(page)
            if len(page) < REMOTE_ID_PAGE_SIZE:
                # A short response must really end the table before we price its index.
                if page and any(block['results'] for block in read_page(page[-1], 1)):
                    raise ValueError('REMOTE_ID_PAGE_TRUNCATED')
                break
            cursor = page[-1]
        loaded[table] = ids
    # Cache hint only; every import still reads authoritative remote IDs.
    receipt_file = source / receipt_name
    save(receipt_file, dict(database_id=state.get('database_id'), ids=loaded))
    if committee_source is not None:
        save(Path(committee_source) / 'd1-loaded.json', dict(database_id=state.get('database_id'), ids={'committee_decisions': loaded.get('committee_decisions', [])}))
    # Key indexes before any document: a table indexed after loading (심판례 ~14만) could no longer
    # be indexed within one day's write limit. The remote catalog, not the state file, decides.
    existing = {str(r.get('name')) for block in execute(base + ['--command', "SELECT name FROM sqlite_master WHERE type='index';"])
                for r in block.get('results', [])}
    for table in KEY_COLUMNS:
        if tables is not None and table not in tables:
            continue  # another database's table: its index is neither built nor dropped here
        name = index_name(table)
        stale = sorted(n for n in existing if n.startswith(table + '_key') and n != name)
        if name in existing and not stale:
            continue
        cost = SCHEMA_RESERVE if name in existing else index_cost(len(loaded.get(table, [])))
        if cost > daily_limit:
            raise ValueError('INDEX_BUDGET_IMPOSSIBLE')
        path = out / f'index-{table}.sql'
        # A new index is built first and the old one is dropped on a later run, so a Worker still sending
        # the old expression keeps an index seek until the new Worker is deployed.
        path.write_text(index_sql(table) if name not in existing
                        else ''.join(f'DROP INDEX IF EXISTS {n};\n' for n in stale), encoding='utf-8')
        if not write(path, cost):
            state['index_pending'] = dict(table=table, day=day, cost=cost)
            save(state_file, state)
            return state  # nothing else today; the next run starts with this index
        if table == 'precedents' and name not in existing:
            # One-time evidence for the exact-match switch: stored case numbers that do not start
            # with a digit or carry other characters (the old lookup skipped a prefix before the year).
            odd = execute(base + ['--command', "SELECT case_no FROM precedents WHERE case_no NOT GLOB '[0-9]*' "
                                  "OR case_no GLOB '*[^0-9가-힣]*' LIMIT 20;"])
            state['key_outliers'] = dict(day=day, precedents=[str(r.get('case_no')) for b in odd for r in b.get('results', [])])
    state.pop('index_pending', None)
    state['index_sha256'] = digest(index_sql().encode('utf-8'))
    save(state_file, state)
    # Inspect actual DB size before each admission, leaving a conservative SQL
    # payload multiplier for the next FTS index growth.
    # Remote D1 exposes size_after in query metadata. Avoid relying on PRAGMAs
    # that its SQL allowlist may reject even though local SQLite permits them.
    sizes = execute(base + ['--command', 'SELECT 1 AS capacity_probe;'])
    size = sizes[-1].get('meta', {}).get('size_after')
    if type(size) is not int or size < 0:
        raise ValueError('REMOTE_DATABASE_SIZE_MISSING')
    remaining = cap - max(ledger['reserved'], ledger['rows_written'])
    if remaining <= 0:
        return state
    if past_deadline():
        state.setdefault('last_build', {})['stopped_for_deadline'] = 'DEADLINE'
        if clock() == day:
            record_counts(state, state_file, out, loaded, day, write, tables)
        save(state_file, state)
        return state
    chunk_documents = WRITE_CHUNK_DOCUMENTS
    if model['mode'] == 'conservative':
        chunk_documents = min(chunk_documents, CALIBRATION_DOCUMENTS - ledger['documents_written'])
        if chunk_documents <= 0:
            if committee_source is None:
                return state
            chunk_documents = WRITE_CHUNK_DOCUMENTS
    report = build(source, out, loaded, daily_limit=remaining, model=model, scope=scope,
                   max_batch_documents=chunk_documents, committee_source=committee_source, committee_model=committee_model,
                   tables=tables, day_cap=daily_limit, verified=verified)
    stopped = {}
    for batch in report['batches']:
        if batch['day'] != 1:
            break
        if past_deadline():
            stopped['stopped_for_deadline'] = 'DEADLINE'  # between batches, never inside one
            break
        is_committee = bool(batch['ids'].get('committee_decisions'))
        active_model = committee_model if is_committee and committee_model else model
        counter = 'committee_documents_written' if is_committee else 'documents_written'
        if active_model['mode'] == 'conservative' and ledger.get(counter, 0) + batch['documents'] > CALIBRATION_DOCUMENTS:
            if not is_committee and committee_source is not None:
                continue
            break
        file = out / batch['path']
        if digest(file.read_bytes()) != batch['sha256']:
            raise ValueError('SQL_BATCH_SHA_MISMATCH')
        if size + file.stat().st_size * 16 + 1_000_000 > DB_LIMIT:
            # No room for the next batch: end today's loading normally (counts and receipts below still
            # run) and keep the stop on the state, with the first day of an unbroken run, for the monitor.
            previous = state.get('capacity_stop') or {}
            state['capacity_stop'] = dict(reason='CAPACITY_RESERVE', day=day, size=size,
                                          first_day=previous.get('first_day', day),
                                          batch_bytes=file.stat().st_size)
            stopped['stopped_for_capacity'] = 'CAPACITY_RESERVE'
            save(state_file, state)
            break
        if not write(file, batch['write_units'], batch):
            break
        for table, ids in batch['ids'].items():
            loaded[table].extend(ids)
        save(receipt_file, dict(database_id=state.get('database_id'), ids=loaded))
        if committee_source is not None:
            save(Path(committee_source) / 'd1-loaded.json', dict(database_id=state.get('database_id'), ids={'committee_decisions': loaded.get('committee_decisions', [])}))
        size = observed_size[0] if type(observed_size[0]) is int and observed_size[0] >= 0 else size + file.stat().st_size * 16
    if 'stopped_for_capacity' not in stopped:
        state.pop('capacity_stop', None)
    if deadline is None or clock() == day:
        # A run stopped by the new UTC day leaves the counts to the next run (no write in a closed window).
        record_counts(state, state_file, out, loaded, day, write, tables)
    # The durable GitHub state stays small: SQL ID inventories belong to the
    # build artifact, not duplicated into the quota/measurement ledger.
    state.update(last_build={k: report[k] for k in ('selected_documents', 'skipped_ids', 'estimated_days',
                 'scope_selection', 'budget_model', 'status', 'stopped_for_budget')}, updated_utc=day)
    state['last_build'].update(stopped)
    save(state_file, state)
    return state


def progress(source, out, state_file, tables=None, receipt_name='d1-loaded.json'):
    tables = selected_tables(tables)
    manifest = strict_json((source / 'manifest.json').read_bytes()) if (source / 'manifest.json').exists() else {}
    report = strict_json((out / 'build-report.json').read_bytes()) if (out / 'build-report.json').exists() else {}
    state = strict_json(state_file.read_bytes()) if state_file.exists() else {}
    next_day = (datetime.strptime(utc_day(), '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
    next_policy = budget_model(state, next_day)
    capacity = (DAILY_LIMIT * next_policy['documents'] * 2 // (next_policy['rows_written'] * 3)
                if next_policy['mode'] == 'measured' else 'UNMEASURED')
    docs = manifest.get('documents', [])
    loaded_total = sum(d.get('documents_written', 0) for d in state.get('days', {}).values())
    totals = [manifest.get('catalogs', {}).get(t, {}).get('total') for t in (TARGETS if report.get('scope_selection', {}).get('scope') == 'committee' else DEFAULT_TARGETS)]
    written = lambda d: d.get('documents_written', 0)  # noqa: E731
    if tables is not None:
        # One database of several: its own catalogs, and what its remote ID inventory (this database's
        # receipt) holds — never documents another database (or an earlier layout) loaded.
        totals = list(report.get('catalog_totals', {}).values()) if report.get('tables') == list(tables) else [None]
        receipt_file = source / receipt_name
        receipt = strict_json(receipt_file.read_bytes()) if receipt_file.exists() else {}
        ids = receipt.get('ids', {}) if receipt.get('database_id') == state.get('database_id') else {}
        loaded_total = sum(len(ids.get(t, [])) for t in tables)
        written = lambda d: d.get('documents_written', 0) + d.get('committee_documents_written', 0)  # noqa: E731
    estimated_total = sum(totals) if totals and all(type(n) is int for n in totals) else None
    successful_days = [written(d) for d in state.get('days', {}).values() if written(d) > 0]
    # Observed daily throughput includes the time cap; row-only capacity is not an ETA.
    rate = sum(successful_days) / len(successful_days) if successful_days else 0
    if isinstance(capacity, int):
        rate = min(rate, capacity)
    remaining_days = math.ceil(max(0, estimated_total - loaded_total) / rate) if estimated_total is not None and rate else '미측정'
    summary = (f"- 이번 실행 {state.get('last_run', {}).get('elapsed_minutes', 0):.2f}분 · "
               f"누적 적재 {loaded_total:,}행 / 추정 전체 {estimated_total if estimated_total is not None else '미측정'}행 · "
               f"남은 예상 실행 일수 {remaining_days}일")
    skipped = dict(state.get('last_run', {}).get('permanent_failures_skipped', {}))
    too_large = sum(f.get('reason') == 'ROW_TOO_LARGE' for f in report.get('pending_or_failed', []))
    if too_large:
        skipped['ROW_TOO_LARGE'] = too_large
    stop = report.get('stopped_for_budget')
    skipped_line = f"- Permanent source failures skipped: {sum(skipped.values())}"
    if skipped:
        skipped_line += ' (' + ', '.join(f'{reason}={count}' for reason, count in sorted(skipped.items())) + ')'
    lines = ['# Precedent D1 progress', summary, skipped_line]
    if tables is not None:
        lines.append(f"- Tables: {', '.join(tables)}")
    capacity_stop = state.get('capacity_stop')
    if isinstance(capacity_stop, dict):
        lines.append(f"- CAPACITY_RESERVE: 다음 배치가 들어갈 자리 없음({capacity_stop.get('first_day')}부터 {capacity_stop.get('day')}까지, "
                     f"size={capacity_stop.get('size')}) — 이어지면 DB 크기를 확인")
    if state.get('last_build', {}).get('stopped_for_deadline'):
        lines.append('- DEADLINE: 마감 시각에 배치 사이에서 멈춤(남은 문서는 다음 실행이 이어 감)')
    lines += [
             '- 적재 행은 문서 행(FTS 쓰기 제외); 전체 카탈로그 수는 tax 범위의 상한. 일수는 관측 일별 처리량 기준 추정이며 초기에는 미측정.', f"- Collection: {manifest.get('status', 'NOT_STARTED')}; documents={len(docs)}, success={sum(e['status']=='SUCCESS' for e in docs)}"
             + (f"; partial public export, catalogs={','.join(manifest['partial_targets'])}" if manifest.get('partial_targets') else ''),
             f"- D1 database ID: {state.get('database_id', 'NOT_PREPARED')}; name={state.get('database_name', 'NOT_PREPARED')}",
             f"- Catalog totals: {json.dumps(report.get('catalog_totals', manifest.get('catalogs', {})), ensure_ascii=False)}",
             f"- Build: {report.get('status', 'NOT_BUILT')}; skipped IDs={report.get('skipped_ids', 0)}; current-window policy plan days={report.get('estimated_days', '?')}"
             + (f"; day ended at {stop['target']}/{stop['id']} ({stop['reason']})" if stop else ''),
             f"- Tokenizer={report.get('tokenizer', 'trigram')}; local estimated DB bytes={report.get('local_database_bytes', '?')}",
             f"- UTC write ledger: {json.dumps(state.get('days', {}), sort_keys=True)}",
             f"- Next UTC day budget ({next_day}): {json.dumps(next_policy, ensure_ascii=False, sort_keys=True)}; estimated documents/day={capacity}",
             f"- Scope: {json.dumps(report.get('scope_selection', {}), ensure_ascii=False)}",
             '- Independent official-original comparison and event-time applicability: REVIEW_REQUIRED.']
    for e in docs:
        if e['status'] == 'FAILED':
            lines.append(f"- FAILED {e['target']}/{e['id']}: {e['reason']}")
    return '\n'.join(lines) + '\n'


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--source', type=Path, default=Path('release/precedent-collection'))
    ap.add_argument('--out', type=Path, default=Path('release/precedent-sql'))
    ap.add_argument('--loaded', type=Path, help='JSON {precedents:[id],interpretations:[id],tribunal_decisions:[id]}')
    ap.add_argument('--state', type=Path, default=Path('release/precedent-d1-state.json'))
    ap.add_argument('--tokenizer', choices=['trigram', 'unicode61'], default='trigram')
    ap.add_argument('--load', action='store_true')
    ap.add_argument('--progress', action='store_true')
    ap.add_argument('--config', type=Path)
    ap.add_argument('--database')
    ap.add_argument('--scope', choices=('tax', 'all', 'committee'), default='tax')
    ap.add_argument('--claimed-day', help='UTC day reserved durably by the workflow')
    ap.add_argument('--wrangler', default='mcp/node_modules/.bin/wrangler')
    args = ap.parse_args()
    if args.progress:
        print(progress(args.source, args.out, args.state), end='')
        return 0
    try:
        if args.load:
            if not args.config or not args.database:
                raise ValueError('REMOTE_CONFIG_REQUIRED')
            remote_load(args.source, args.out, args.state, args.config, args.database, args.wrangler,
                        day=args.claimed_day, scope=args.scope)
        else:
            loaded = strict_json(args.loaded.read_bytes()) if args.loaded else None
            state = strict_json(args.state.read_bytes()) if args.state.exists() else {}
            build(args.source, args.out, loaded, args.tokenizer, model=budget_model(state, utc_day()), scope=args.scope)
    except Exception:
        print('PRECEDENT_D1_BUILD_OR_LOAD_FAILED')
        return 1
    print('PRECEDENT_D1_READY')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

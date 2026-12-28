"""Build the local SQLite semantic index and score queries with FTS5 or Python BM25."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from math import log
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import mkstemp
from time import perf_counter
from unicodedata import normalize

import card_store
import init_db
from card_store import read_card
from init_db import ROOT, bank_root, connect, corpus_revision, enable_corpus_revision, main_db_path
from profile_rules import get_active_rubric_version

INDEX_NAME = 'semantic_index.sqlite3'
VOCAB = ROOT / 'config/concepts.json'
TOKENIZER_VERSION = 'han-bigram-v2'
FIELDS = ('controlled_terms', 'key_move', 'facts', 'stem_text', 'options_text')
WEIGHTS = (6.0, 3.0, 2.0, 1.0, 0.7)
CONTROLLED_BOOST = 5.0
FIELD_SQL = ', '.join(FIELDS)
HAN = re.compile(r'([\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]+)')
SINGLE_HAN = frozenset('力功热熵压能波光熔核')
OTHER_TOKENS = re.compile(r'\d+(?:\.\d+)?|[^\W\d_]+|[=+\-±×÷*/^%<>≤≥≈≠√∝°·]')
SYMBOLS = str.maketrans({'−': '-', '–': '-'})
OPTION_MARK = re.compile(r'(?<!\S)([A-HＡ-Ｈ])[ \t]*[.．、](?!\d)')


def normalized(text):
    return normalize('NFKC', text).lower().translate(SYMBOLS)


def bigrams(text):
    """Tokenize both index fields and queries into unicode61-compatible words."""
    for index, chunk in enumerate(HAN.split(normalized(text))):
        if index % 2:
            yield from (a + b for a, b in zip(chunk, chunk[1:]))
            yield from (char for char in chunk if char in SINGLE_HAN)
        else:
            for match in OTHER_TOKENS.finditer(chunk):
                token = match[0]
                if not token.isalnum() and '.' not in token:
                    yield f'sym{ord(token):x}'
                else:
                    yield token.replace('.', 'd')


def fts5_available():
    try:
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='unicode61')")
            db.execute("INSERT INTO probe VALUES ('动量')")
            return db.execute("SELECT bm25(probe) FROM probe WHERE probe MATCH '动量'").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def labels(item):
    return (item['name'], *item['aliases'])


def expand_query(description, tokens, vocabulary):
    normalized_query = normalized(description)
    controlled = set()
    expanded = dict.fromkeys(tokens)
    for item in vocabulary:
        for label in labels(item):
            term = normalized(label).strip()
            if not term:
                continue
            left = r'(?<![a-z0-9])' if term[0].isascii() and term[0].isalnum() else ''
            right = r'(?![a-z0-9])' if term[-1].isascii() and term[-1].isalnum() else ''
            if re.search(left + re.escape(term) + right, normalized_query):
                controlled.add(item['id'])
                expanded.update(dict.fromkeys(bigrams(item['name'])))
                break
    return tuple(expanded), controlled


def strip_options(text):
    matches = list(OPTION_MARK.finditer(text))
    for i, (first, second) in enumerate(zip(matches, matches[1:])):
        if normalize('NFKC', first[1] + second[1]) != 'AB':
            continue
        ends = [mark.start() for mark in matches[i+1:]] + [len(text)]
        options = (text[mark.end():end].strip() for mark, end in zip(matches[i:], ends))
        return text[:first.start()].rstrip(), ' '.join(options)
    return text, ''


def block_text(block):
    def runs_text(runs):
        return ''.join(run.get('value', run.get('text', '')) for run in runs
                       if run['kind'] in ('text', 'omml'))

    if block['kind'] == 'paragraph':
        return runs_text(block['runs'])
    return ' '.join(runs_text(runs) for row in block['rows'] for cell in row for runs in cell)


def index_path(db):
    """Use the sidecar beside this main database, never the program's default bank."""
    path = main_db_path(db)
    if path is None or path.name.casefold() == INDEX_NAME or bank_root(db, flat_root=card_store.ROOT) is None:
        return None
    name = INDEX_NAME if path.name == 'physics_bank.sqlite3' else f'{path.name}.{INDEX_NAME}'
    return path.with_name(name)


def option_text(row, root, *, missing=None):
    stem, inline = strip_options(row['stem_text'])
    if root is None:
        return stem, inline
    try:
        card = read_card(row['id'], row['card_relpath'], root=root)
    except FileNotFoundError:
        if missing is not None:
            missing.append((root / row['card_relpath']).relative_to(root).as_posix())
        return stem, inline
    options = [block_text(block) for section in (card, *card.get('parts', ()))
               for option in section.get('options', ()) for block in option['blocks']]
    return stem, ' '.join(options).strip() or inline


def vocabulary_for(db):
    """Include bank-specific terms without invalidating the original bank's index."""
    raw = VOCAB.read_bytes()
    items = json.loads(raw)['items']
    fingerprint = sha256(raw)
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='concepts'").fetchone():
        known = {item['id'] for item in items}
        for ident, name, aliases in db.execute('SELECT id, name, aliases_json FROM concepts ORDER BY id'):
            if ident not in known:
                term = dict(id=ident, name=name, aliases=json.loads(aliases))
                items.append(term)
                fingerprint.update(json.dumps(term, sort_keys=True).encode())
    return fingerprint.hexdigest(), items


def concept_rows(db):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_concepts'").fetchone():
        yield from db.execute('SELECT question_id, concept_id FROM question_concepts ORDER BY 1, 2')


def question_rows(db, rubric_version):
    return db.execute("""
        SELECT q.id, q.card_relpath, q.stem_text, coalesce(p.key_move, '') AS key_move,
               coalesce(p.facts, '') AS facts
        FROM questions q LEFT JOIN question_profiles p
          ON p.question_id=q.id AND p.part_id='' AND p.rubric_version=? AND p.overall_level IS NOT NULL
        ORDER BY q.id
    """, (rubric_version,))


def document_rows(db, vocabulary, *, rubric_version, missing=None):
    terms = {item['id']: ' '.join(' '.join(bigrams(label)) for label in labels(item)) for item in vocabulary}
    linked = defaultdict(list)
    for ident, term in concept_rows(db):
        if term in terms:
            linked[ident].append(terms[term])
    root = bank_root(db, flat_root=card_store.ROOT)
    # Use a private cursor even when called by query_bank with its own cursor.
    connection = db.connection if isinstance(db, sqlite3.Cursor) else db
    rows = question_rows(connection, rubric_version)
    rows.row_factory = sqlite3.Row
    for row in rows:
        stem, options = option_text(row, root, missing=missing)
        yield (row['id'], ' '.join(linked.get(row['id'], ())),
               *(' '.join(bigrams(value)) for value in (row['key_move'], row['facts'], stem, options)))


def corpus_digest(db, rubric_version):
    """Fingerprint the indexed inputs under the caller's read snapshot."""
    digest = sha256(rubric_version.encode('utf-8'))
    for row in concept_rows(db):
        digest.update(json.dumps(tuple(row), ensure_ascii=False).encode('utf-8') + b'\n')
    digest.update(b'\n')
    # Published changes to card text/options use a new content-addressed path.
    for row in question_rows(db, rubric_version):
        digest.update(json.dumps(tuple(row), ensure_ascii=False).encode('utf-8') + b'\n')
    return digest.hexdigest()


def check_missing_cards(db, paths):
    """Only revisit cards that were absent when indexing. Older sidecars lack this key."""
    if not paths:
        return
    root = bank_root(db, flat_root=card_store.ROOT)
    if root is None or not isinstance(paths, list):
        raise ValueError('旁路索引缺卡记录无效')
    for path in paths:
        if not isinstance(path, str) or Path(path).anchor or '..' in Path(path).parts:
            raise ValueError('旁路索引缺卡路径无效')
        if (root / path).is_file():
            raise ValueError('缺失题卡已恢复，旁路索引过期，请重建索引')


def build_index(*, root=None):
    with closing(connect(readonly=True, root=root)) as source:
        index = index_path(source)
        if index is None:
            raise ValueError('无法从当前主库确定独立的旁路索引路径')
        return _build_index(source, index, root=root)


def _build_index(source, index, *, root):
    started = perf_counter()
    has_fts = fts5_available()
    descriptor, temporary = mkstemp(dir=index.parent, prefix='.semantic-index-', suffix='.sqlite3')
    os.close(descriptor)
    temporary = Path(temporary)
    try:
        with closing(sqlite3.connect(temporary)) as target, target:
            source.execute('BEGIN')
            vocab_hash, vocabulary = vocabulary_for(source)
            rubric = get_active_rubric_version(source)
            revision = corpus_revision(source)
            before = corpus_digest(source, rubric)
            count = source.execute('SELECT count(*) FROM questions').fetchone()[0]
            target.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            target.execute('CREATE TABLE semantic_documents (question_id TEXT NOT NULL UNIQUE, ' +
                           ', '.join(f'{name} TEXT NOT NULL' for name in FIELDS) + ')')
            missing = []
            target.executemany(f'INSERT INTO semantic_documents (question_id, {FIELD_SQL}) VALUES (?,?,?,?,?,?)',
                               document_rows(source, vocabulary, rubric_version=rubric, missing=missing))
            meta = dict(corpus_sha256=before, source_rows=count, corpus_revision=revision,
                        rubric_version=rubric, vocabulary_sha256=vocab_hash,
                        tokenizer_version=TOKENIZER_VERSION, fts5=has_fts)
            target.executemany('INSERT INTO metadata VALUES (?,?)',
                               ((key, json.dumps(value)) for key, value in meta.items()))
            if missing:
                target.execute("INSERT INTO metadata VALUES ('missing_cards', ?)", (json.dumps(missing),))
            if has_fts:
                target.execute(f"""CREATE VIRTUAL TABLE semantic_fts USING fts5(
                    {FIELD_SQL}, content='semantic_documents', tokenize='unicode61 remove_diacritics 0')""")
                target.execute("INSERT INTO semantic_fts(semantic_fts) VALUES ('rebuild')")
                target.execute("INSERT INTO semantic_fts(semantic_fts, rank) VALUES ('integrity-check',1)")
            if (target.execute('SELECT count(*) FROM semantic_documents').fetchone()[0] != count
                    or target.execute('PRAGMA quick_check').fetchall() != [('ok',)]):
                raise ValueError('旁路索引行数或完整性校验失败')
        source.rollback()
        with closing(connect(readonly=True, root=root)) as current:
            current.execute('BEGIN')
            if (main_db_path(current) != main_db_path(source)
                    or corpus_digest(current, get_active_rubric_version(current)) != before
                    or vocabulary_for(current)[0] != vocab_hash):
                raise ValueError('构建期间检索语料或词表有更新，请重新构建')
            check_missing_cards(current, missing)
        os.replace(temporary, index)
    finally:
        temporary.unlink(missing_ok=True)
    return dict(meta, index=str(index), bytes=index.stat().st_size, seconds=round(perf_counter() - started, 3))


def python_bm25(documents, query_terms):
    """Score normalized fields with the same corpus statistics and weights as FTS5."""
    wanted = set(query_terms)
    hit_counts = Counter()
    matches = {}
    total_length = count = 0
    for ident, *fields in documents:
        length = 0
        hits = Counter()
        for field, weight in zip(fields, WEIGHTS):
            tokens = field.split()
            length += len(tokens)
            for token in tokens:
                if token in wanted:
                    hits[token] += weight
        total_length += length
        count += 1
        if hits:
            matches[ident] = length, hits
            hit_counts.update(hits.keys())
    if not matches:
        return {}
    average = total_length/count
    idf = {token: max(log((count - hits + .5)/(hits + .5)), 1e-6) for token, hits in hit_counts.items()}
    return {ident: sum(idf[token] * frequency * 2.2 / (frequency + 1.2 * (.25 + .75 * length/average))
                       for token, frequency in hits.items())
            for ident, (length, hits) in matches.items()}


def current_corpus(db, meta, rubric_version):
    revision = corpus_revision(db)
    if revision and meta.get('corpus_revision'):
        return revision == meta['corpus_revision'] and rubric_version == meta.get('rubric_version')
    # Older banks/sidecars and databases with missing triggers retain full verification.
    return meta['corpus_sha256'] == corpus_digest(db, rubric_version)


def lexical_scores(db, vocab_hash, vocabulary, tokens, *, rubric_version):
    fallback = '已通过 PHYSICS_SEMANTIC_FORCE_PYTHON=1 强制降级' if (
        os.environ.get('PHYSICS_SEMANTIC_FORCE_PYTHON') == '1') else ''
    path = index_path(db)
    if path and path.is_file() and not path.is_symlink():
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as index:
                index.execute('BEGIN')
                meta = {key: json.loads(value) for key, value in index.execute('SELECT key,value FROM metadata')}
                if (meta.get('tokenizer_version') != TOKENIZER_VERSION
                        or meta.get('vocabulary_sha256') != vocab_hash
                        or not meta.get('corpus_sha256')
                        or not current_corpus(db, meta, rubric_version)):
                    raise ValueError('旁路索引已过期或检索语料不同')
                check_missing_cards(db, meta.get('missing_cards'))
                if not fallback and meta.get('fts5'):
                    expression = ' OR '.join(f'"{token}"' for token in tokens)
                    weights = ', '.join(map(str, WEIGHTS))
                    try:
                        return {ident: -score for ident, score in index.execute(f"""
                            SELECT d.question_id, bm25(semantic_fts, {weights})
                            FROM semantic_fts JOIN semantic_documents d ON d.rowid=semantic_fts.rowid
                            WHERE semantic_fts MATCH ?
                        """, (expression,))}
                    except sqlite3.OperationalError as exc:
                        fallback = f'SQLite FTS5 无法查询（{exc}）'
                print(f"语义检索 · {fallback or '旁路索引未启用 SQLite FTS5'}，使用纯 Python bigram BM25",
                      file=sys.stderr)
                return python_bm25(index.execute(f'SELECT question_id, {FIELD_SQL} FROM semantic_documents'), tokens)
        except (OSError, ValueError, sqlite3.DatabaseError) as exc:
            reason = f'旁路索引不可用（{exc}）'
    else:
        reason = '旁路索引未构建'
    print(f'语义检索 · {reason}，读取当前主库与活跃题卡，使用纯 Python bigram BM25',
          file=sys.stderr)
    return python_bm25(document_rows(db, vocabulary, rubric_version=rubric_version), tokens)


def semantic_scores(db, description, has_concepts, *, rubric_version=None):
    tokens = tuple(bigrams(description))
    if not tokens:
        return None
    db.execute('SAVEPOINT semantic_read')
    try:
        vocab_hash, vocabulary = vocabulary_for(db)
        tokens, controlled = expand_query(description, tokens, vocabulary)
        rubric = get_active_rubric_version(db) if rubric_version is None else rubric_version
        scores = lexical_scores(db, vocab_hash, vocabulary, tokens, rubric_version=rubric)
        if controlled and has_concepts:
            for ident, count in db.execute("""
                SELECT question_id, count(*) FROM question_concepts
                WHERE concept_id IN (SELECT value FROM json_each(?)) GROUP BY question_id
            """, (json.dumps(sorted(controlled)),)):
                scores[ident] = scores.get(ident, 0.0) + CONTROLLED_BOOST * count
    finally:
        db.execute('RELEASE semantic_read')
    return scores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enable-revision', action='store_true', help='为旧主库安装语料更新触发器后重建索引')
    args = parser.parse_args()
    try:
        if args.enable_revision:
            if not init_db.DB.is_file():
                raise ValueError('主库不存在')
            with closing(connect()) as source, source:
                source.execute('BEGIN IMMEDIATE')
                get_active_rubric_version(source)
                enable_corpus_revision(source)
        result = build_index()
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f'构建语义索引失败 · {exc}\n')
    if not result['fts5']:
        print('SQLite FTS5 不可用，已构建词元缓存，查询将使用纯 Python bigram BM25', file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

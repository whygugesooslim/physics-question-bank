"""从已脱敏的完整库提取指定年份的 05 池高考真题，或独立核验已提交的示例。"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image

from build_semantic_index import (INDEX_NAME, TOKENIZER_VERSION, build_index, corpus_digest,
                                  document_rows, vocabulary_for)
from card_store import card_directory, read_card
from init_db import BANK_META, DB, ROOT, SAMPLE_ROOT, SCHEMA, config, connect, json_line
from pack_lock import _card_material
from profile_rules import V2, get_active_rubric_version, validate_whole_profile

PRIVATE_TABLES = ('students', 'student_aliases', 'student_progress', 'student_results',
                  'student_history', 'student_events', 'packs')
CARD_META = ('id', 'content_hash', 'family_id', 'family_algo_version', 'topic_code', 'topic_name',
             'question_type', 'status', 'solution_source')
CARD_FIELDS = CARD_META + ('stem', 'options', 'parts', 'answer', 'solution')
# 原词表缺少这四个主考点。仅对无任何关联的整题按 4d-v2 技能标签补词，不改完整库。
GAPS = {
    '矢量与标量': ('P1.vectors_and_scalars', '矢量与标量', ['矢量', '标量']),
    '涡流': ('P12.eddy_current', '涡流', ['涡电流']),
    '光的偏振': ('P14.polarization', '光的偏振', ['透振方向']),
    'α衰变': ('P16.radioactive_decay', '放射性衰变', ['α衰变', 'β正衰变']),
}
PRIVATE = re.compile(r'/(?:Users|home|Volumes|private|var/folders)/|[a-z]:[/\\]+Users[/\\]|file://|'
                     r'(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w.-]+\.[a-z]{2,}', re.I)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def fill_gaps(db):
    for ident, topic, tags, evidence in db.execute("""
        SELECT q.id, q.topic_code, p.skill_tags_json, p.key_move FROM questions q
        JOIN question_profiles p ON p.question_id=q.id AND p.part_id='' AND p.rubric_version=?
        WHERE NOT EXISTS (SELECT 1 FROM question_concepts WHERE question_id=q.id)
    """, (V2,)).fetchall():
        matches = [GAPS[t] for t in json.loads(tags) if t in GAPS]
        require(len(matches) == 1, f'{ident} 缺少考点，需检查原卷后补充词表')
        code, name, aliases = matches[0]
        require(code.startswith(topic + '.'), f'{ident} 补充考点与板块不符')
        db.execute("""INSERT OR IGNORE INTO concepts(id,name,dimension,topic_code,aliases_json)
                      VALUES(?,?,'concept',?,?)""", (code, name, topic, json_line(aliases)))
        db.execute("""INSERT INTO question_concepts(question_id,concept_id,role,confidence,evidence)
                      VALUES(?,?,'primary','rule',?)""", (ident, code, evidence))


def card_source(db, ident):
    return dict(db.execute("""SELECT pool, source_file, source_question_no, year, region,
        legacy_star, source_position AS index_position FROM main.question_sources
        WHERE question_id=? ORDER BY source_file, source_position LIMIT 1""", (ident,)).fetchone())


def extract(root, year):
    (root / 'db').mkdir()
    with closing(sqlite3.connect(root / 'db' / DB.name, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(SCHEMA + BANK_META + ';')
        db.execute("ATTACH DATABASE ? AS src", (DB.as_uri() + '?mode=ro',))
        db.execute('BEGIN')
        for table in PRIVATE_TABLES:
            require(not db.execute(f'SELECT 1 FROM src.{table} LIMIT 1').fetchone(),
                    '仅可从已脱敏的完整库重建示例，日常教学库请使用 --check')
        db.execute("""CREATE TEMP TABLE chosen AS SELECT DISTINCT question_id FROM src.question_sources
                      WHERE pool='05' AND year=?""", (year,))
        require(db.execute('SELECT 1 FROM chosen').fetchone(), f'05 池没有 {year} 年真题')
        db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version',?)", (V2,))
        # 从新库的表结构取列，排除生成列及源库可能多出的私人字段。只复制选中年份的出处。
        for table, where in (
            ('concepts', '1'), ('questions', 'id IN chosen'),
            ('question_parts', 'question_id IN chosen'),
            ('question_sources', "pool='05' AND year=?"),
            ('question_profiles', "question_id IN chosen AND rubric_version='4d-v2'"),
            ('question_concepts', 'question_id IN chosen'),
            ('question_concept_scopes', 'question_id IN chosen'),
        ):
            columns = [row[1] for row in db.execute(f'PRAGMA main.table_info({table})')]
            values = ["''" if key in ('created_at', 'updated_at') else key for key in columns]
            db.execute(f"INSERT INTO main.{table} ({','.join(columns)}) SELECT {','.join(values)} FROM src.{table} "
                       f'WHERE {where} ORDER BY 1,2', (year,) if '?' in where else ())
        fill_gaps(db)
        for row in db.execute('SELECT id,card_relpath FROM main.questions ORDER BY id').fetchall():
            ident = row['id']
            original = read_card(ident, row['card_relpath'])
            card = {key: original[key] for key in CARD_FIELDS}
            card.update(source=card_source(db, ident), issues=[])
            folder = card_directory(ident, root=root)
            folder.mkdir(parents=True)
            _card_material(card, card_directory(ident), folder)
            (folder / 'card.json').write_bytes((json_line(card) + '\n').encode())
            db.execute('UPDATE main.questions SET card_relpath=? WHERE id=?',
                       (f'cards/{ident}/card.json', ident))
    build_index(root=root)


def verify(root, year):
    expected = {root / 'db' / DB.name, root / 'db' / INDEX_NAME}
    topics = {item['code'] for item in config()['topics']}
    with closing(connect(readonly=True, root=root)) as db, closing(
            sqlite3.connect((root / 'db' / INDEX_NAME).as_uri() + '?mode=ro', uri=True)) as index:
        for conn in (db, index):
            require(conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
                    and not conn.execute('PRAGMA foreign_key_check').fetchone(), '数据库或外键异常')
        for table in PRIVATE_TABLES:
            require(not db.execute(f'SELECT 1 FROM {table}').fetchone(), f'{table} 含个人记录')
        require(get_active_rubric_version(db) == V2, '活动画像不是 4d-v2')
        rows = db.execute('SELECT * FROM questions ORDER BY id').fetchall()
        require(rows, '示例题库为空')
        ids = {row['id'] for row in rows}
        for table in ('question_sources', 'question_concepts', 'question_concept_scopes'):
            require({r[0] for r in db.execute(f'SELECT question_id FROM {table}')} == ids, f'{table} 覆盖不全')
        for scope in db.execute('SELECT * FROM question_concept_scopes'):
            required = set(json.loads(scope['required_topics_json']))
            require(scope['scope_status'] == 'complete' and required and required <= topics,
                    f"{scope['question_id']} 已授范围有误")
        for source in db.execute('SELECT * FROM question_sources'):
            name = source['source_file']
            require(source['pool'] == '05' and source['year'] == year and source['region']
                    and not re.search(r'[/\\]|模拟|模考|联考|调研|一模|二模|三模', name), '存在不合规的题源')
        require(not db.execute('SELECT 1 FROM question_profiles WHERE rubric_version<>?', (V2,)).fetchone(),
                '示例不分发退役画像')
        profiles = db.execute("SELECT * FROM question_profiles WHERE part_id='' AND rubric_version=?", (V2,))
        require({p['question_id'] for p in profiles} == ids, '整题画像缺失')
        for p in db.execute("SELECT * FROM question_profiles WHERE part_id=''"):
            validate_whole_profile(p, expected_version=p['rubric_version'])
        for row in rows:
            ident = row['id']
            folder = card_directory(ident, root=root)
            card = read_card(ident, row['card_relpath'], root=root)
            require(set(card) == set(CARD_FIELDS) | {'source', 'issues'} and card['issues'] == []
                    and card['source'] == card_source(db, ident), f'{ident} 题卡字段或出处不一致')
            require(card['status'] == 'ready' and card['answer'] and card['solution'] and
                    all(card[k] == row[k] for k in CARD_META), f'{ident} 题卡与主库不一致')
            expected.add(folder / 'card.json')
            for rel in _card_material(card, folder)[1]:
                path = folder / rel
                expected.add(path)
                with Image.open(path) as image:
                    require(not image.getexif() and not {'exif', 'comment', 'xmp', 'Author'} & image.info.keys(),
                            f'{ident} 插图含附加元数据')
                    image.load()
        vocab_hash, vocabulary = vocabulary_for(db)
        meta = {k: json.loads(v) for k, v in index.execute('SELECT key,value FROM metadata')}
        require(meta['corpus_sha256'] == corpus_digest(db, V2) and meta['source_rows'] == len(ids)
                and meta['vocabulary_sha256'] == vocab_hash and meta['tokenizer_version'] == TOKENIZER_VERSION,
                '语义索引已过期')
        actual = index.execute('SELECT * FROM semantic_documents ORDER BY question_id')
        require(list(actual) == list(document_rows(db, vocabulary, rubric_version=V2)), '语义索引内容不一致')
        sources = db.execute('SELECT count(*) FROM question_sources').fetchone()[0]
    require({f for f in root.rglob('*') if f.is_file() and f.name != '.DS_Store'} == expected,
            '示例库含未引用文件或缺少文件')
    size = sum(p.stat().st_size for p in expected)
    require(size <= 20_000_000, f'示例库超过 20 MB，当前 {size} 字节')
    for path in expected:
        if path.suffix in ('.json', '.sqlite3'):
            require(not PRIVATE.search(path.read_bytes().decode('utf-8', 'ignore')), f'需复核隐私字段 {path.name}')
    return dict(year=year, questions=len(ids), sources=sources, images=len(expected)-len(ids)-2,
                bytes=size, active=V2, private_rows=0)


def protect_local_files(stage):
    # 允许重复生成相同的数据，不让整目录替换丢掉本地修改或额外文件。
    changes = subprocess.check_output(['git', 'ls-files', '--modified', '--others', '-z', '--',
                                       SAMPLE_ROOT.relative_to(ROOT).as_posix()], cwd=ROOT)
    for name in changes.decode().split('\0'):
        if not name or Path(name).name == '.DS_Store':
            continue
        path = ROOT / name
        new = stage / path.relative_to(SAMPLE_ROOT)
        require(not path.is_symlink() and (not path.exists() or
                (new.is_file() and path.read_bytes() == new.read_bytes())),
                f'示例目录有未保存的本地改动，请先移出或提交 {name}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--year', type=int, default=2024)
    parser.add_argument('--check', action='store_true', help='只核验示例库，无需完整库')
    args = parser.parse_args()
    if args.check:
        report = verify(SAMPLE_ROOT, args.year)
    else:
        with TemporaryDirectory(dir=SAMPLE_ROOT.parent) as tmp:
            stage = Path(tmp).resolve() / 'sample'
            stage.mkdir()
            extract(stage, args.year)
            report = verify(stage, args.year)
            old = stage.parent / 'old'
            if SAMPLE_ROOT.exists():
                protect_local_files(stage)
                SAMPLE_ROOT.rename(old)
            try:
                stage.rename(SAMPLE_ROOT)
            except OSError:
                if old.exists():
                    old.rename(SAMPLE_ROOT)
                raise
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

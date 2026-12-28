"""Initialize the independent bank and share its storage conventions."""
import json
import os
import argparse
from contextlib import closing, contextmanager
import shutil
import sqlite3
import sys
from pathlib import Path
from xml.etree import ElementTree

from profile_rules import DIMENSIONS, PROFILE_COLUMNS, V2

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ROOT = ROOT / 'examples' / 'gaokao_sample'
DB = ROOT / 'db/physics_bank.sqlite3'
PDF_CONFIG = ROOT / 'config/pdf_sources.json'
FONTS = ROOT / 'vendor/fonts'


def resolve_soffice(override=None):
    """Find the requested, bundled, or system LibreOffice executable."""
    explicit = override or os.environ.get('SOFFICE_PATH')
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path.resolve()
        found = shutil.which(str(path)) if path.name == str(path) else None
        if found:
            return Path(found).resolve()
        raise FileNotFoundError(f'指定的 LibreOffice 不存在：{path}')
    office = ROOT / 'vendor/libreoffice'
    if sys.platform == 'win32':
        portable = office/'win'
        candidates = [portable/'App/libreoffice/program/soffice.exe',
                      portable/'LibreOfficePortable.exe', portable/'program/soffice.exe']
        candidates.extend(Path(os.environ[key])/'LibreOffice/program/soffice.exe'
                          for key in ('ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)') if key in os.environ)
    elif sys.platform == 'darwin':
        location = 'LibreOffice.app/Contents/MacOS/soffice'
        candidates = [office/'mac'/location, Path('/Applications')/location, Path.home()/'Applications'/location]
    else:
        candidates = []
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    found = shutil.which('soffice')
    if found:
        return Path(found).resolve()
    raise FileNotFoundError('找不到 LibreOffice，请准备 vendor/libreoffice 或指定 --soffice')


@contextmanager
def office_environment(work):
    """Generate local Fontconfig paths and expose fonts to Windows GDI during export."""
    fonts = list(FONTS.glob('*.ttf')) + list(FONTS.glob('*.otf'))
    env = dict(os.environ, TMPDIR=str(work), XDG_CACHE_HOME=str(work/'cache'),
               PYTHONDONTWRITEBYTECODE='1')
    if not fonts and (sys.platform not in ('darwin', 'linux') or env.get('FONTCONFIG_FILE')):
        yield env
        return
    if fonts:
        tree = ElementTree.parse(ROOT/'config/fonts.conf')
        tree.getroot().find('dir').text = str(FONTS.resolve())
    elif sys.platform == 'linux':
        # Keep the distribution's system directories, substitutions and caches.
        system = Path('/etc/fonts/fonts.conf')
        if not system.is_file():
            yield env
            return
        tree = ElementTree.parse(ROOT/'config/fonts.conf')
        tree.getroot().remove(tree.getroot().find('dir'))
        ElementTree.SubElement(tree.getroot(), 'include').text = str(system)
    else:
        # Headless LibreOffice on macOS may see only its bundled Latin fonts.
        # Keep the system font search and cache local to this conversion.
        from layout import font
        tree = ElementTree.ElementTree(ElementTree.fromstring(
            '<fontconfig><cachedir/><alias><family>SimSun</family>'
            '<prefer><family/></prefer></alias></fontconfig>'))
        tree.getroot().find('alias/prefer/family').text = font('chinese')
        for directory in (Path('/System/Library/Fonts'), Path('/Library/Fonts'), Path.home()/'Library/Fonts'):
            if directory.is_dir():
                ElementTree.SubElement(tree.getroot(), 'dir').text = str(directory)
    tree.getroot().find('cachedir').text = str(work/'font-cache')
    config_path = work/'fonts.conf'
    tree.write(config_path, encoding='utf-8', xml_declaration=True)
    env['FONTCONFIG_FILE'] = str(config_path)
    if sys.platform != 'win32':
        yield env
        return
    from ctypes import WinDLL, c_wchar_p
    gdi = WinDLL('gdi32')
    add, remove = gdi.AddFontResourceW, gdi.RemoveFontResourceW
    add.argtypes = remove.argtypes = [c_wchar_p]
    registered = []
    try:
        for font in fonts:
            if not add(str(font)):
                raise OSError(f'Windows 无法加载字体：{font}')
            registered.append(font)
        yield env
    finally:
        for font in reversed(registered):
            remove(str(font))


def office_command(override):
    path = resolve_soffice(override)
    console = path.with_suffix('.com')
    return str(console if sys.platform == 'win32' and path.name.lower() == 'soffice.exe'
               and console.is_file() else path)
FAMILY_VERSION_COLUMN = "family_algo_version TEXT NOT NULL DEFAULT 'legacy'"
QUESTIONS = f"""CREATE TABLE IF NOT EXISTS questions (
 id TEXT PRIMARY KEY, family_id TEXT NOT NULL, content_hash TEXT NOT NULL UNIQUE,
 topic_code TEXT NOT NULL, topic_name TEXT NOT NULL,
 question_type TEXT NOT NULL CHECK(question_type IN ('单选','多选','实验','计算','填空')),
 stem_text TEXT NOT NULL, has_images INTEGER NOT NULL CHECK(has_images IN (0,1)),
 has_solution INTEGER NOT NULL CHECK(has_solution IN (0,1)), card_relpath TEXT NOT NULL,
 solution_source TEXT NOT NULL DEFAULT 'missing' CHECK(solution_source IN ('official','ai_verified','missing')),
 status TEXT NOT NULL CHECK(status IN ('ready','incomplete','duplicate','solution_conflict')),
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 {FAMILY_VERSION_COLUMN},
 CHECK (has_solution = (solution_source <> 'missing'))
);"""

HISTORY_COLUMNS = (
    "history_status TEXT NOT NULL DEFAULT 'unknown' "
    "CHECK (history_status IN ('unknown','partial','complete'))",
    "history_report TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(history_report))",
)

STUDENTS_TABLE = f"""
CREATE TABLE IF NOT EXISTS students (
 student TEXT PRIMARY KEY,
 grade TEXT NOT NULL DEFAULT '',
 level TEXT NOT NULL DEFAULT '',
 progress TEXT NOT NULL DEFAULT '',
 target TEXT NOT NULL DEFAULT '',
 notes TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL,
 {HISTORY_COLUMNS[0]},
 {HISTORY_COLUMNS[1]}
);
"""
RESULT_EVENT_COLUMNS = (
    'event_id TEXT REFERENCES student_events(event_id)',
    'error_type TEXT',
    "assistance TEXT CHECK (assistance IN ('independent','assisted','unknown'))",
)
RESULTS_TABLE = """
CREATE TABLE IF NOT EXISTS student_results (
 student TEXT NOT NULL,
 paper_number TEXT NOT NULL,
 question_id TEXT NOT NULL REFERENCES questions(id),
 score REAL,
 max_score REAL,
 status TEXT NOT NULL CHECK(status IN ('correct','partial','wrong','ungraded')),
 error_reason TEXT NOT NULL DEFAULT '',
 reviewed INTEGER NOT NULL DEFAULT 0 CHECK(reviewed IN (0,1)),
 recorded_at TEXT NOT NULL,{event_columns}
 PRIMARY KEY (student,paper_number,question_id)
);
"""
STUDENT_SCHEMA = STUDENTS_TABLE + RESULTS_TABLE.format(event_columns='')
STUDENT_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS student_aliases (
 alias TEXT PRIMARY KEY,
 student TEXT NOT NULL REFERENCES students(student)
);
CREATE TABLE IF NOT EXISTS student_events (
 event_id TEXT PRIMARY KEY,
 student TEXT NOT NULL REFERENCES students(student),
 occurred_at TEXT NOT NULL,
 kind TEXT NOT NULL CHECK (kind IN ('note','correction','adopt')),
 source TEXT NOT NULL,
 raw_text TEXT NOT NULL,
 structured_json TEXT CHECK (structured_json IS NULL OR json_valid(structured_json)),
 applied_at TEXT,
 corrects_event_id TEXT REFERENCES student_events(event_id),
 created_at TEXT NOT NULL,
 CHECK ((structured_json IS NULL AND applied_at IS NULL)
     OR (structured_json IS NOT NULL AND applied_at IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS student_progress (
 student TEXT NOT NULL REFERENCES students(student),
 topic_code TEXT NOT NULL,
 status TEXT NOT NULL CHECK (status IN ('taught','not_taught')),
 since TEXT,
 event_id TEXT NOT NULL REFERENCES student_events(event_id),
 PRIMARY KEY (student, topic_code)
) WITHOUT ROWID;
"""


def ensure_student_history_schema(db):
    """Install the two coverage columns inside the caller's write transaction."""
    for statement in STUDENT_SCHEMA.strip().rstrip(';').split(';'):
        db.execute(statement)
    columns = {row[1] for row in db.execute('PRAGMA table_info(students)')}
    for definition in HISTORY_COLUMNS:
        if definition.split()[0] not in columns:
            db.execute(f'ALTER TABLE students ADD COLUMN {definition}')


def ensure_student_schema(db):
    """Add D4 tables and nullable result columns in the caller's write transaction."""
    ensure_student_history_schema(db)
    for statement in STUDENT_EVENTS_SCHEMA.strip().rstrip(';').split(';'):
        db.execute(statement)
    columns = {row[1] for row in db.execute('PRAGMA table_info(student_results)')}
    for definition in RESULT_EVENT_COLUMNS:
        if definition.split()[0] not in columns:
            db.execute(f'ALTER TABLE student_results ADD COLUMN {definition}')


def student_upgrade_needed(db, *, packs=False):
    """Detect legacy DDL before taking a recovery point or modifying the bank."""
    required = {'students', 'student_results', 'student_aliases', 'student_events', 'student_progress'}
    if packs:
        required.update(('packs', 'student_history'))
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not required <= tables:
        return True
    for table, definitions in (('students', HISTORY_COLUMNS), ('student_results', RESULT_EVENT_COLUMNS)):
        columns = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        if any(d.split()[0] not in columns for d in definitions):
            return True
    return packs and 'pack_id' not in {r[1] for r in db.execute('PRAGMA table_info(student_history)')}


def history_coverage(db, student):
    """Read coverage without upgrading old databases or creating student rows."""
    try:
        row = db.execute('SELECT history_status,history_report FROM students WHERE student=?',
                         (student,)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) not in ('no such table: students', 'no such column: history_status',
                            'no such column: history_report'):
            raise
        row = None
    if row is None:
        return dict(status='unknown', unresolved_count=0, report=None, sources={})
    report = json.loads(row[1])
    sources = report.get('sources', {})
    return dict(status=row[0], unresolved_count=sum(item['unresolved_count'] for item in sources.values()),
                report=report.get('report'), sources=sources)


def used_questions(db, student):
    """Return known assignment and result IDs and their current families."""
    if student is None:
        return set(), set()
    from student_identity import resolve_existing_student
    owner = resolve_existing_student(db, student)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    fact_tables = [table for table in ('student_history', 'student_results') if table in tables]
    if not fact_tables:
        return set(), set()
    union = ' UNION '.join(f'SELECT question_id FROM {table} WHERE student=?' for table in fact_tables)
    rows = db.execute(f'''WITH used AS ({union})
        SELECT used.question_id, q.family_id FROM used LEFT JOIN questions q ON q.id=used.question_id
    ''', (owner,) * len(fact_tables)).fetchall()
    return {row[0] for row in rows}, {row[1] for row in rows if row[1] is not None}


CONFIDENCE_RANK = {level: rank for rank, level in enumerate(('rule', 'llm', 'consensus', 'reviewed'))}

CONCEPT_LINK_TABLE = """CREATE TABLE IF NOT EXISTS question_concepts (
 question_id TEXT NOT NULL REFERENCES questions(id), concept_id TEXT NOT NULL REFERENCES concepts(id),
 role TEXT NOT NULL CHECK(role IN ('primary','secondary','prereq')), scope TEXT NOT NULL DEFAULT 'whole',
 confidence TEXT NOT NULL CHECK(confidence IN ('rule','llm','consensus','reviewed')), evidence TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(question_id,concept_id)
) WITHOUT ROWID;"""

CONCEPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS concepts (
 id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL UNIQUE,
 dimension TEXT NOT NULL CHECK(dimension IN ('concept','model','method')),
 topic_code TEXT, curriculum_topic TEXT,
 aliases_json TEXT NOT NULL CHECK(json_valid(aliases_json) AND json_type(aliases_json)='array'),
 definition TEXT NOT NULL DEFAULT ''
);
""" + CONCEPT_LINK_TABLE + """
CREATE INDEX IF NOT EXISTS question_concepts_concept_role ON question_concepts(concept_id,role,question_id);
CREATE INDEX IF NOT EXISTS question_concepts_question_role ON question_concepts(question_id,role);
CREATE TABLE IF NOT EXISTS question_concept_scopes (
 question_id TEXT PRIMARY KEY NOT NULL REFERENCES questions(id),
 scope_status TEXT NOT NULL DEFAULT 'unverified' CHECK(scope_status IN ('complete','partial','unverified')),
 required_topics_json TEXT NOT NULL DEFAULT '[]'
  CHECK(json_valid(required_topics_json) AND json_type(required_topics_json)='array'),
 input_hash TEXT NOT NULL DEFAULT '', vocab_version TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS question_concept_rejections (
 question_id TEXT NOT NULL REFERENCES questions(id), concept_id TEXT NOT NULL REFERENCES concepts(id),
 reason TEXT NOT NULL DEFAULT '', reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(question_id,concept_id)
) WITHOUT ROWID;
"""

PROFILE_TABLE = """CREATE TABLE IF NOT EXISTS question_profiles (
 question_id TEXT REFERENCES questions(id), part_id TEXT NOT NULL DEFAULT '', rubric_version TEXT NOT NULL,
 info INTEGER CHECK(info BETWEEN 0 AND 3),
 insight INTEGER CHECK(insight BETWEEN 0 AND 3),
 integration INTEGER CHECK(integration BETWEEN 0 AND 3),
 reasoning_load INTEGER CHECK(reasoning_load BETWEEN 0 AND 3),
 math_load INTEGER CHECK(math_load BETWEEN 0 AND 3),
 execution INTEGER GENERATED ALWAYS AS (max(reasoning_load,math_load)) STORED,
 context_role TEXT CHECK(context_role IN ('functional','decorative','none')),
 facts TEXT NOT NULL, key_move TEXT NOT NULL, after_hint TEXT NOT NULL,
 skill_tags_json TEXT NOT NULL CHECK(json_valid(skill_tags_json)),
 derived_tags_json TEXT NOT NULL CHECK(json_valid(derived_tags_json)),
 overall_level TEXT CHECK(overall_level IN ('L1','L2','L3','L4','L5')),
 review_status TEXT NOT NULL CHECK(review_status IN ('draft','reviewed')),
 PRIMARY KEY(question_id,part_id,rubric_version),
 CHECK (overall_level IS NULL OR (
   info IS NOT NULL AND insight IS NOT NULL AND integration IS NOT NULL
   AND reasoning_load IS NOT NULL AND math_load IS NOT NULL AND context_role IS NOT NULL
 ))
) WITHOUT ROWID"""
PROFILE_INDEX = """CREATE INDEX IF NOT EXISTS profile_question_part_rubric_level_review
 ON question_profiles(question_id,part_id,rubric_version,overall_level,review_status)"""
PROFILE_TRIGGER = """CREATE TRIGGER IF NOT EXISTS check_profile_part BEFORE INSERT ON question_profiles
WHEN NEW.part_id <> '' AND NOT EXISTS (
 SELECT 1 FROM question_parts WHERE question_id=NEW.question_id AND part_id=NEW.part_id
)
BEGIN SELECT RAISE(ABORT,'unknown question part'); END"""
BANK_META = "CREATE TABLE IF NOT EXISTS bank_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID"

FAMILY_OVERRIDES = """CREATE TABLE IF NOT EXISTS family_overrides (
 question_id TEXT PRIMARY KEY REFERENCES questions(id),
 family_id TEXT NOT NULL,
 reason TEXT NOT NULL,
 decided_by TEXT NOT NULL CHECK(decided_by IN ('reviewed','consensus','llm')),
 decided_at TEXT NOT NULL,
 build_id TEXT NOT NULL DEFAULT ''
)"""


PACKS_TABLE = """CREATE TABLE IF NOT EXISTS packs (
 pack_id TEXT PRIMARY KEY,
 student TEXT NOT NULL,
 pack_number TEXT NOT NULL,
 theme TEXT NOT NULL,
 rubric_version TEXT NOT NULL,
 spec_hash TEXT NOT NULL,
 lock_hash TEXT NOT NULL,
 lock_json TEXT NOT NULL CHECK (json_valid(lock_json)),
 audit_json TEXT NOT NULL CHECK (json_valid(audit_json)),
 adopted_at TEXT NOT NULL,
 UNIQUE (student,pack_number)
);"""
HISTORY_PACK_COLUMN = 'pack_id TEXT REFERENCES packs(pack_id)'

_QUESTION_SCHEMA = QUESTIONS + """
CREATE TABLE IF NOT EXISTS family_pixel_aliases (
 fingerprint TEXT PRIMARY KEY, family_id TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS question_content_aliases (
 content_hash TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions(id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS question_family ON questions(family_id);
CREATE INDEX IF NOT EXISTS question_filter ON questions(status, topic_code, question_type);
CREATE TABLE IF NOT EXISTS question_parts (
 question_id TEXT REFERENCES questions(id), part_id TEXT NOT NULL CHECK(part_id <> ''),
 depends_on TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(depends_on)),
 max_points REAL CHECK(max_points >= 0), stem_text TEXT NOT NULL,
 PRIMARY KEY(question_id,part_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS question_sources (
 question_id TEXT REFERENCES questions(id), pool TEXT NOT NULL, source_file TEXT NOT NULL,
 source_question_no TEXT NOT NULL, year INTEGER, region TEXT, legacy_star TEXT, source_position INTEGER NOT NULL,
 PRIMARY KEY(question_id,pool,source_file,source_position)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS source_question_pool_year_region ON question_sources(question_id,pool,year,region);
CREATE INDEX IF NOT EXISTS source_pool_year ON question_sources(pool,year);
""" + PROFILE_TABLE + ";\n" + PROFILE_INDEX + ";\n" + PROFILE_TRIGGER + ";\n"
_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS student_history (
 student TEXT NOT NULL, question_id TEXT REFERENCES questions(id),
 pack_number TEXT NOT NULL, theme TEXT NOT NULL,
 used_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,{pack_column}
 PRIMARY KEY(student,pack_number,question_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS history_student_question ON student_history(student,question_id);
"""
_BANK_SCHEMA = _QUESTION_SCHEMA + _HISTORY_SCHEMA.format(pack_column='') + STUDENT_SCHEMA
SCHEMA = (_QUESTION_SCHEMA + PACKS_TABLE
          + _HISTORY_SCHEMA.format(pack_column=f'\n {HISTORY_PACK_COLUMN},') + STUDENTS_TABLE
          + STUDENT_EVENTS_SCHEMA + RESULTS_TABLE.format(event_columns='\n ' + ',\n '.join(RESULT_EVENT_COLUMNS) + ',')
          + FAMILY_OVERRIDES + ";\n" + CONCEPT_SCHEMA)


def ensure_pack_schema(db):
    """Install pack storage inside the caller's write transaction, keeping old history keys."""
    db.execute(PACKS_TABLE)
    if 'pack_id' not in {row[1] for row in db.execute('PRAGMA table_info(student_history)')}:
        db.execute(f'ALTER TABLE student_history ADD COLUMN {HISTORY_PACK_COLUMN}')


def ensure_family_schema(db):
    """Install D1 metadata explicitly, without opening cards or committing the caller's work."""
    db.execute('SAVEPOINT family_schema')
    try:
        if 'family_algo_version' not in {row[1] for row in db.execute('PRAGMA table_info(questions)')}:
            db.execute(f'ALTER TABLE questions ADD COLUMN {FAMILY_VERSION_COLUMN}')
        db.execute(FAMILY_OVERRIDES)
    except BaseException:
        db.execute('ROLLBACK TO family_schema')
        raise
    finally:
        db.execute('RELEASE family_schema')


def ensure_concept_tables(db):
    """Install the concept tables inside the caller's transaction without reading cards."""
    existing = db.execute("SELECT sql FROM sqlite_schema WHERE name='question_concepts' AND type='table'").fetchone()
    upgrade = existing is not None and "'consensus'" not in existing[0]
    db.execute('SAVEPOINT concept_tables')
    try:
        if upgrade:
            columns = 'question_id,concept_id,role,scope,confidence,evidence'
            db.execute(CONCEPT_LINK_TABLE.replace('IF NOT EXISTS question_concepts', 'question_concepts_next', 1))
            db.execute(f'INSERT INTO question_concepts_next ({columns}) SELECT {columns} FROM question_concepts')
            db.execute('DROP TABLE question_concepts')
            db.execute('ALTER TABLE question_concepts_next RENAME TO question_concepts')
        for statement in CONCEPT_SCHEMA.strip().rstrip(';').split(';'):
            db.execute(statement)
        if upgrade and db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('考点关联表迁移后外键校验失败')
    except BaseException:
        db.execute('ROLLBACK TO concept_tables')
        raise
    finally:
        db.execute('RELEASE concept_tables')


def main_db_path(db):
    """Read the actual main file from a connection or a query cursor."""
    filename = next((row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main'), None)
    return Path(filename).resolve() if filename else None


def bank_root(db, *, flat_root=None):
    """Only a known layout can supply external cards for this connection."""
    path = main_db_path(db)
    if path is None:
        return None
    if path.parent.name == 'db':
        return path.parent.parent
    # A flat layout must agree with both explicitly configured locations.
    if flat_root is not None and path == DB.resolve() and path.parent == flat_root.resolve():
        return path.parent
    return None


def require_bank(db):
    """Recognize the question index shared by legacy and current banks, before any DDL."""
    columns = {r[1]: r[5] for r in db.execute('PRAGMA main.table_info(questions)')}
    if (columns.get('id') != 1 or not {'family_id', 'content_hash', 'topic_code', 'question_type',
                                      'card_relpath', 'status'} <= columns.keys()):
        raise ValueError('主库为空或缺少物理题库核心结构，请核实数据库路径或从备份恢复')


def connect(*, readonly=False, create=False, root=None):
    """Only explicit initialization may create a database or open an empty file."""
    if readonly and create:
        raise ValueError('只读连接不能建库')
    if root is not None and not readonly:
        raise ValueError('独立题库仅支持只读连接')
    path = DB if root is None else Path(root).absolute() / 'db/physics_bank.sqlite3'
    if root is not None and path.resolve() != path:
        raise ValueError('独立题库不能使用重定向路径')
    if not create and not path.is_file():
        label = '主库' if root is None else '独立题库'
        raise sqlite3.OperationalError(f'{label}不存在，请核实数据库路径：{path}')
    mode = 'rwc' if create else 'ro' if readonly else 'rw'
    conn = sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=120000')
        conn.execute('PRAGMA foreign_keys=ON')
        if not create or conn.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
            require_bank(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def config():
    return json.loads((ROOT / 'config/taxonomy.json').read_text(encoding='utf-8'))


def json_line(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def migrate_questions(db):
    """Keep the existing identities, indexes, profiles and student history."""
    if 'solution_source' in {column['name'] for column in db.execute('PRAGMA table_info(questions)')}:
        return
    db.execute('PRAGMA foreign_keys=OFF')
    try:
        db.execute('BEGIN IMMEDIATE')
        if 'solution_source' not in {column['name'] for column in db.execute('PRAGMA table_info(questions)')}:
            columns = {row['name'] for row in db.execute('PRAGMA table_info(questions)')}
            definition = QUESTIONS.replace('questions (', 'questions_next (', 1)
            family_version = ',family_algo_version' if 'family_algo_version' in columns else ''
            if not family_version:
                definition = definition.replace(f' {FAMILY_VERSION_COLUMN},\n', '')
            db.execute(definition)
            db.execute(f"""
                INSERT INTO questions_next
                (id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
                 has_images,has_solution,card_relpath,solution_source,status,created_at{family_version})
                SELECT id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
                       has_images,has_solution,card_relpath,
                       CASE WHEN has_solution=1 THEN 'official' ELSE 'missing' END,status,created_at{family_version}
                FROM questions
            """)
            db.execute('DROP TABLE questions')
            db.execute('ALTER TABLE questions_next RENAME TO questions')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('建库迁移后外键校验失败')
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute('PRAGMA foreign_keys=ON')


def migrate_profile_schema(conn, *, initial_version=V2):
    """Upgrade the profile table and metadata without opening any cards."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        columns = {row[1]: row for row in conn.execute('PRAGMA table_xinfo(question_profiles)')}
        if not columns:
            raise ValueError('缺少 question_profiles 表，请先初始化业务表')
        if columns['execution'][6] != 3 or set(PROFILE_COLUMNS) != {k for k, row in columns.items() if row[6] == 0}:
            raise ValueError('question_profiles 表结构与迁移清单不符')
        table_sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='question_profiles'").fetchone()[0]
        compact = ''.join(table_sql.lower().split())
        needs_copy = (any(columns[key][3] for key in (*DIMENSIONS, 'context_role'))
                      or 'check(overall_levelisnullor(' not in compact)
        if needs_copy:
            schema_objects = [row[0] for row in conn.execute(
                "SELECT sql FROM sqlite_schema WHERE tbl_name='question_profiles' "
                "AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type,name")]
            conn.execute(PROFILE_TABLE.replace('question_profiles (', 'question_profiles_next (', 1))
            writable = ','.join(PROFILE_COLUMNS)
            tables = ('question_profiles', 'question_profiles_next')
            conn.execute(f'INSERT INTO {tables[1]} ({writable}) SELECT {writable} FROM {tables[0]}')
            counts = [conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in tables]
            compared = writable + ',execution'
            if counts[0] != counts[1] or any(conn.execute(
                    f'SELECT {compared} FROM {left} EXCEPT SELECT {compared} FROM {right}').fetchone()
                    for left, right in (tables, tables[::-1])):
                raise ValueError('画像迁移前后的行数或内容不一致')
            conn.execute('DROP TABLE question_profiles')
            conn.execute('ALTER TABLE question_profiles_next RENAME TO question_profiles')
            for definition in schema_objects:
                conn.execute(definition)
        conn.execute(PROFILE_INDEX)
        conn.execute(PROFILE_TRIGGER)
        conn.execute(BANK_META)
        conn.execute("INSERT INTO bank_meta(key,value) VALUES ('active_rubric_version',?) "
                     "ON CONFLICT(key) DO NOTHING", (initial_version,))
        if conn.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('画像迁移后外键校验失败')
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return needs_copy


# Only indexed fields invalidate the search cache. A fresh token also distinguishes
# two independently edited copies of the same bank, unlike a shared integer counter.
CORPUS_COLUMNS = {
    'questions': 'id,card_relpath,stem_text',
    'question_profiles': 'question_id,part_id,rubric_version,overall_level,key_move,facts',
    'question_concepts': 'question_id,concept_id',
}
CORPUS_TRIGGERS = {
    f'corpus_v1_{table}_{action}': (table, 'UPDATE OF ' + columns if action == 'update' else action.upper())
    for table, columns in CORPUS_COLUMNS.items() for action in ('insert', 'update', 'delete')
}


def corpus_revision(db):
    installed = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='trigger' AND name GLOB 'corpus_v1_*'")}
    if not CORPUS_TRIGGERS.keys() <= installed:
        return None
    row = db.execute("SELECT value FROM bank_meta WHERE key='corpus_revision'").fetchone()
    return row[0] if row else None


def enable_corpus_revision(db):
    if not db.in_transaction:
        raise ValueError('安装语料更新触发器需要写事务')
    if corpus_revision(db):
        return
    for name, (table, action) in CORPUS_TRIGGERS.items():
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {action} ON {table}
            BEGIN
              UPDATE bank_meta SET value=lower(hex(randomblob(16))) WHERE key='corpus_revision';
            END""")
    db.execute("""INSERT OR REPLACE INTO bank_meta(key,value)
                  VALUES('corpus_revision',lower(hex(randomblob(16))))""")


def initialize():
    from card_store import atomic_json, provenance, read_card

    DB.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(create=True)) as connection, connection:
        fresh = connection.execute("""
            SELECT 1 FROM sqlite_schema WHERE type='table'
            AND name IN ('questions','question_parts','question_sources','question_profiles',
                         'student_history','students','student_results','concepts','question_concepts',
                         'question_concept_scopes','question_concept_rejections') LIMIT 1
        """).fetchone() is None
        if not fresh and student_upgrade_needed(connection, packs=True):
            from history_migration import backup_database
            backup_database(DB)
        connection.execute(QUESTIONS)
        migrate_questions(connection)
        connection.executescript(SCHEMA if fresh else _BANK_SCHEMA + CONCEPT_SCHEMA)
        migrate_profile_schema(connection)
        connection.execute('BEGIN IMMEDIATE')
        ensure_student_schema(connection)
        ensure_pack_schema(connection)
        ensure_concept_tables(connection)
        enable_corpus_revision(connection)
        for row in connection.execute('SELECT id,card_relpath,solution_source FROM questions'):
            card = read_card(row['id'], row['card_relpath'])
            actual = provenance(card)
            if actual != row['solution_source']:
                raise ValueError(f"{row['id']} 的题卡与索引解析出处不一致")
            if 'solution_source' not in card:
                card['solution_source'] = actual
                atomic_json(ROOT / row['card_relpath'], card)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--student-tables-only', action='store_true', help='仅升级学情表、历史覆盖与事件列')
    modes.add_argument('--migrate-profiles-only', action='store_true', help='只迁移画像表和活动量规元数据')
    args = parser.parse_args()
    if args.student_tables_only or args.migrate_profiles_only:
        if not DB.is_file():
            parser.error('主库不存在')
        with closing(connect()) as connection, connection:
            if args.migrate_profiles_only:
                migrate_profile_schema(connection)
            elif student_upgrade_needed(connection):
                from history_migration import backup_database
                connection.execute('BEGIN IMMEDIATE')
                backup_database(DB)
                ensure_student_schema(connection)
    else:
        initialize()
    print(DB)

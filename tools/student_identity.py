"""Resolve student names without loading the CLI, query engine or teaching configuration."""
from difflib import get_close_matches


class StudentError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = dict(code=code, message=message, **details)


def known_student(db, name, tables=None, *, include_history=True):
    """An exact legacy fact key reserves its name even before a profile exists."""
    if tables is None:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    profile = 'students' in tables and db.execute(
        'SELECT 1 FROM students WHERE student=?', (name,)).fetchone()
    alias = 'student_aliases' in tables and db.execute(
        'SELECT student FROM student_aliases WHERE alias=?', (name,)).fetchone()
    if alias and alias[0] != name:
        if profile or _has_facts(db, name, tables):
            raise StudentError('STUDENT_AMBIGUOUS', '该姓名有独立档案或旧记录，又是另一学生的别名，请核实归属',
                               student=name)
        owner = alias[0]
        if ('students' not in tables or not db.execute(
                'SELECT 1 FROM students WHERE student=?', (owner,)).fetchone() or db.execute(
                'SELECT 1 FROM student_aliases WHERE alias=? AND student<>?', (owner, owner)).fetchone()):
            raise StudentError('STUDENT_AMBIGUOUS', '别名对应的学生档案缺失或归属不明，请核实', student=name)
        return owner
    if profile or (include_history and _has_facts(db, name, tables)):
        return name
    return None


def _has_facts(db, name, tables):
    return any(table in tables and db.execute(
        f'SELECT 1 FROM {table} WHERE student=? LIMIT 1', (name,)).fetchone()
        for table in ('student_history', 'student_results'))


def resolve_student(db, student, *, include_history=False):
    """New facts require a registered profile. Read operations may opt into old keys."""
    if not isinstance(student, str) or not student.strip():
        raise StudentError('STUDENT_UNRESOLVED', '须提供规范姓名或登记别名', candidates=[])
    student = student.strip()
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    owner = known_student(db, student, tables, include_history=include_history)
    if owner is not None:
        return owner
    names = set()
    if 'students' in tables:
        names.update(r[0] for r in db.execute('SELECT student FROM students'))
    if 'student_aliases' in tables:
        names.update(r[0] for r in db.execute('SELECT alias FROM student_aliases'))
    raise StudentError('STUDENT_UNRESOLVED', '未找到规范姓名或登记别名，请核实学生姓名',
                       student=student, candidates=get_close_matches(student, sorted(names), n=5))


def resolve_existing_student(db, student):
    return resolve_student(db, student, include_history=True)

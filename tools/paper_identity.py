"""Resolve an adopted paper by student and number, using only its frozen whole questions."""
import json


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone() is not None


def whole_questions(lock):
    """Position is one-based. Older whole-question locks may omit part_id."""
    items = lock.get('ordered_items') if isinstance(lock, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError('采用清单缺少整题题序')
    ids = []
    for position, item in enumerate(items, 1):
        if (not isinstance(item, dict) or type(item.get('position')) is not int
                or item['position'] != position or item.get('part_id', '') != ''
                or not isinstance(item.get('question_id'), str) or not item['question_id'].strip()):
            raise ValueError(f'采用清单第 {position} 个整题题位无效')
        ids.append(item['question_id'])
    if len(ids) != len(set(ids)):
        raise ValueError('采用清单同一题 ID 对应多个题位')
    return tuple(ids)


def adopted_questions(db, student, number):
    # Some old imports have a table named packs but no adopted-lock schema.
    if not {'student', 'pack_number', 'lock_json'} <= {r[1] for r in db.execute('PRAGMA table_info(packs)')}:
        return None
    rows = db.execute('SELECT lock_json FROM packs WHERE student=? AND pack_number=? LIMIT 2',
                      (student, number)).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or not isinstance(rows[0][0], str):
        raise ValueError('该学生卷号没有唯一可核实的采用清单')
    lock = json.loads(rows[0][0])
    if (not isinstance(lock, dict) or lock.get('student', student) != student
            or lock.get('pack_number', number) != number):
        raise ValueError('采用清单与学生或卷号不符')
    return whole_questions(lock)


def question_position(questions, number, ident):
    if questions is None:
        return None
    if ident not in questions:
        raise ValueError(f'题目 {ident} 不在已采用包 {number} 的整题清单中')
    return questions.index(ident) + 1


def reserved_number(db, student, number):
    """Check a first adoption after excluding an already adopted pack."""
    if db.execute('SELECT 1 FROM student_history WHERE student=? AND pack_number=? LIMIT 1',
                  (student, number)).fetchone():
        return 'student_history'
    if has_table(db, 'student_results') and db.execute(
            'SELECT 1 FROM student_results WHERE student=? AND paper_number=? LIMIT 1',
            (student, number)).fetchone():
        return 'student_results'
    return None

"""Shared difficulty version, storage columns, and whole-profile rules."""
import json
import re
import sqlite3

V1, V2 = '4d-v1', '4d-v2'
VERSIONS = (V1, V2)
DIMENSIONS = ('info', 'insight', 'integration', 'reasoning_load', 'math_load')
EVIDENCE = ('facts', 'key_move', 'after_hint')
PROFILE_COLUMNS = ('question_id', 'part_id', 'rubric_version', *DIMENSIONS, 'context_role',
                   *EVIDENCE, 'skill_tags_json', 'derived_tags_json', 'overall_level', 'review_status')
LEVELS = ('L1', 'L2', 'L3', 'L4', 'L5')
RATED_SQL = "p.overall_level IN ('L1','L2','L3','L4','L5')"
UNRESOLVED = re.compile(r'unresolved:(input_missing|answer_conflict|scoring_unresolved);\s*run_id=\S+')


class ProfileError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(f'{code}: {message}')


def _check_scores(values):
    if any(type(v) is not int or not 0 <= v <= 3 for v in values):
        raise ValueError('Scores must be integers in [0, 3]')


def level_v2(info, insight, integration, reasoning_load, math_load):
    values = (info, insight, integration, reasoning_load, math_load)
    _check_scores(values)
    I, K, C, R, M = values
    if K == 3 or (C == 3 and R == 3) or (K == 2 and (C == 3 or R == 3)):
        return 'L5'
    if K == 2 or max(I, C, R, M) == 3:
        return 'L4'
    if max(I, C, R, M) == 2:
        return 'L3'
    if K == C == R == 0 and I <= 1 and M <= 1:
        return 'L1'
    return 'L2'


def get_active_rubric_version(conn) -> str:
    try:
        row = conn.execute("SELECT value FROM bank_meta WHERE key='active_rubric_version'").fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != 'no such table: bank_meta':
            raise
        row = None
    if row is None:
        raise ProfileError('ACTIVE_RUBRIC_MISSING', '缺少活动量规，请先迁移画像表')
    if row[0] not in VERSIONS:
        raise ProfileError('ACTIVE_RUBRIC_INVALID', f'活动量规值无效：{row[0]!r}')
    return row[0]


def require_active_rubric_version(conn, expected_version):
    active = get_active_rubric_version(conn)
    if active != expected_version:
        raise ProfileError('RUBRIC_VERSION_CHANGED', f'活动量规已从 {expected_version} 切换到 {active}')


def get_whole_profiles(conn, question_ids, *, rubric_version=None, include_unrated=False):
    version = get_active_rubric_version(conn) if rubric_version is None else rubric_version
    if version not in VERSIONS:
        raise ProfileError('PROFILE_INVALID', f'画像版本无效：{version!r}')
    result = dict.fromkeys(question_ids)
    ids = tuple(result)
    level_filter = f' AND ({RATED_SQL} OR p.overall_level IS NULL)' if include_unrated else f' AND {RATED_SQL}'
    batch_size = min(500, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 1)
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset+batch_size]
        marks = ','.join('?' for _ in batch)
        cursor = conn.execute(
            f"SELECT p.* FROM question_profiles p WHERE p.part_id='' AND p.rubric_version=? "
            f"AND p.question_id IN ({marks}){level_filter}", (version, *batch))
        names = [field[0] for field in cursor.description]
        for row in cursor:
            profile = dict(zip(names, row))
            result[profile['question_id']] = profile
    return result


def validate_whole_profile(profile, *, expected_version, require_rated=True):
    if profile is None:
        raise ProfileError('PROFILE_MISSING', f'缺少 {expected_version} 整题画像')
    try:
        row = dict(profile)
    except (TypeError, ValueError) as exc:
        raise ProfileError('PROFILE_INVALID', '画像须为字段记录') from exc
    if row.get('part_id') != '' or expected_version not in VERSIONS or row.get('rubric_version') != expected_version:
        raise ProfileError('PROFILE_INVALID', f'须提供 {expected_version} 整题画像')
    try:
        level = row['overall_level']
        if level is None and require_rated:
            raise ProfileError('PROFILE_UNRATED', '当前版本画像未评级')
        scores = tuple(row[key] for key in DIMENSIONS)
        role = row['context_role']
        review = row['review_status']
        evidence = tuple(row[key] for key in EVIDENCE)
        tags = tuple(json.loads(row[key]) for key in ('skill_tags_json', 'derived_tags_json'))
        if any(not isinstance(field, str) for field in evidence) or review not in ('draft', 'reviewed'):
            raise ValueError('说明字段或复核状态无效')
        if any(not isinstance(group, list) or any(not isinstance(tag, str) or not tag.strip() for tag in group)
               for group in tags):
            raise ValueError('标签须为非空字符串组成的 JSON 数组')
        if level is None:
            if (expected_version != V2 or role is not None or scores != (None,) * len(DIMENSIONS)
                    or review != 'draft' or not UNRESOLVED.fullmatch(evidence[0])
                    or evidence[1:] != ('', '') or any(tags)):
                raise ValueError('未解决画像须包含原因码和 run_id，分量和情境角色为空')
            return
        if level not in LEVELS or role not in ('functional', 'decorative', 'none'):
            raise ValueError('等级或情境角色无效')
        if any(not value.strip() for value in evidence) or len({value.strip() for value in evidence}) != len(EVIDENCE):
            raise ValueError('三栏证据须分别填写')
        if expected_version == V2:
            calculated = level_v2(*scores)
            if level != calculated:
                raise ValueError(f'4d-v2 判级应为 {calculated}，收到 {level}')
        else:
            _check_scores(scores)
    except ProfileError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise ProfileError('PROFILE_INVALID', str(exc)) from exc

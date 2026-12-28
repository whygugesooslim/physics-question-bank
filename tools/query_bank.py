"""Filter bank items and return question or subpart profile evidence."""
import argparse
import hashlib
import json
import random
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from difflib import get_close_matches

from init_db import ROOT, SAMPLE_ROOT, config, connect, used_questions
from profile_rules import (PROFILE_COLUMNS, RATED_SQL, VERSIONS, ProfileError,
                           get_active_rubric_version, validate_whole_profile)


SORTS = {
    'relevance': 'relevance DESC, sort_year DESC NULLS LAST',
    'year_desc': 'sort_year DESC NULLS LAST',
    'level_asc': 'sort_level ASC NULLS LAST',
    'level_desc': 'sort_level DESC NULLS LAST',
    'random': '',
}
QUESTION_TYPES = ('单选', '多选', '实验', '计算', '填空')
SCORE_FILTERS = ('info_min', 'insight_min', 'integration_min', 'exec_max', 'math_max', 'reasoning_max')
TERM_FILTERS = ('concept', 'model', 'method', 'term')
ROLES = ('primary', 'secondary', 'prereq', 'any')
SCOPE_MODES = ('strict', 'best-effort')
CONTEXT_ROLES = ('functional', 'decorative', 'none')
REVIEW_STATUSES = ('draft', 'reviewed')
IMAGE_OPTIONS = ('true', 'false', 'yes', 'no')
TEXT_FIELDS = ('q.stem_text', 'p.facts', 'p.key_move')
KEYWORD_MATCH = "instr(q.stem_text || ' ' || coalesce(p.facts,'') || ' ' || coalesce(p.key_move,''), ?) > 0"
SKILL_MATCH = "EXISTS (SELECT 1 FROM json_each(p.skill_tags_json) WHERE instr(value, ?) > 0)"
PROFILE_FIELDS = (
    'p.part_id,p.info,p.insight,p.integration,p.reasoning_load,p.math_load,p.execution,'
    'p.context_role,p.facts,p.key_move,p.after_hint,p.skill_tags_json,p.derived_tags_json,'
    'p.overall_level,p.review_status,p.rubric_version'
)


def level_range(value):
    match = re.fullmatch(r'L([1-5])(?:-L([1-5]))?', value)
    if match:
        low = int(match[1])
        high = int(match[2] or match[1])
        if low <= high:
            return [f'L{level}' for level in range(low, high + 1)]
    raise argparse.ArgumentTypeError('等级须为 L1–L5 或升序区间（如 L2-L4）')


def add_teaching_scope_argument(parser):
    """The same JSON object is accepted by query, manual, mock and lesson commands."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('教学范围内有重复字段')
        return obj

    class Scope(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            if getattr(namespace, self.dest, None) is not None:
                parser.error('--teaching-scope 只能指定一次')
            try:
                data = json.loads(values, object_pairs_hook=unique)
            except ValueError as exc:
                parser.error(f'--teaching-scope JSON 无效：{exc}')
            if not isinstance(data, dict):
                parser.error('--teaching-scope 须为 JSON 对象')
            setattr(namespace, self.dest, data)

    parser.add_argument('--teaching-scope', action=Scope, metavar='JSON',
                        help='章内上限 stage_limits 和排除词 ID 列表 exclude_terms')


def parse_args(argv=None, ap=None):
    ap = ap or argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--topic', action='append', help='板块码或板块名，可重复')
    ap.add_argument('--type', choices=QUESTION_TYPES)
    ap.add_argument('--keyword', '--kw')
    ap.add_argument('--semantic', help='离线全文与受控词重排，所有硬过滤条件仍生效')
    ap.add_argument('--teaching', help='用口语指定训练目标，如“出点牛二的题”，只选目标与进度均已核实的题')
    ap.add_argument('--taught-through', help='指定教学进度，如“学到牛顿第二定律”，可单独使用')
    add_teaching_scope_argument(ap)
    ap.add_argument('--skill', help='技能标签子串，与 --keyword 同用时匹配任一条件')
    ap.add_argument('--unique-family', action='store_true', help='每个题族只返回排序最靠前的合格题')
    ap.add_argument('--id', action='append')
    ap.add_argument('--part', help='小问 ID，缺省查整题画像')
    for field in SCORE_FILTERS:
        ap.add_argument('--'+field.replace('_', '-'), type=int, choices=range(4))
    ap.add_argument('--context-role', choices=CONTEXT_ROLES)
    ap.add_argument('--tag', action='append')
    for dimension in TERM_FILTERS[:-1]:
        ap.add_argument('--'+dimension, action='append', help='可重复取交集，跨维度唯一匹配时自动改用正确维度')
    ap.add_argument('--term', action='append', help='不限维度查标准 ID、词名或登记别名，可重复取交集')
    ap.add_argument('--role', choices=ROLES,
                    help='指定后每个词均须满足该角色，any 接受任意角色。省略时指定词中至少一项须为 primary')
    progress = ap.add_mutually_exclusive_group()
    progress.add_argument('--up-to', help='按题库顺序学到指定板块（含该板块）')
    progress.add_argument('--allowed-topic', action='append', help='已授板块码或名称，可重复')
    ap.add_argument('--scope-mode', choices=SCOPE_MODES, default='strict')
    ap.add_argument('--student', help='沿用已登记进度，排除该生已用题及同族题')
    ap.add_argument('--all-status', action='store_true')
    ap.add_argument('--level', action='extend', type=level_range, help='等级或闭区间（L2-L4），可重复')
    ap.add_argument('--review-status', choices=REVIEW_STATUSES)
    ap.add_argument('--pool', action='append', help='题源池，可重复')
    ap.add_argument('--year', action='append', type=int, help='出处年份，可重复')
    ap.add_argument('--year-min', type=int)
    ap.add_argument('--year-max', type=int)
    ap.add_argument('--region', action='append', help='考区子串，可重复')
    ap.add_argument('--source-kw', action='append', help='出处路径或卷名子串，可重复')
    ap.add_argument('--exclude-source', action='append', help='仅排除全部出处都命中排除词的题，可重复')
    ap.add_argument('--exclude-topic', action='append', help='排除板块码或板块名，可重复')
    ap.add_argument('--exclude-keyword', '--exkw', action='append',
                    help='排除题干、事实、破题或技能标签命中子串的题，可重复')
    ap.add_argument('--has-images', choices=IMAGE_OPTIONS)
    ap.add_argument('--sort', choices=SORTS, default='relevance')
    ap.add_argument('--seed', type=int, help='随机排序的可复现种子')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--with-meta', action='store_true', help='JSON 对象包含 total、offset、limit、items')
    ap.add_argument('-n','--limit', type=int, default=20)
    ap.add_argument('--offset', type=int, default=0)
    args = ap.parse_args(argv)
    try:
        _validate_query_options(args)
    except ValueError as exc:
        ap.error(str(exc))
    return args


def _validate_query_options(args):
    if args.limit < 1:
        raise ValueError('limit 须为正数')
    if args.offset < 0:
        raise ValueError('offset 须为非负整数')
    if args.with_meta and not args.json:
        raise ValueError('--with-meta 须与 --json 一起使用')
    for field in ('teaching', 'taught_through'):
        value = getattr(args, field, None)
        if value is not None and not value.strip():
            raise ValueError(f'--{field.replace("_", "-")} 须为非空文本')
    if args.year_min is not None and args.year_max is not None and args.year_min > args.year_max:
        raise ValueError('year-min 不得大于 year-max')
    if args.role and not any(getattr(args, field) for field in TERM_FILTERS):
        raise ValueError('--role 须与 --concept、--model、--method 或 --term 一起使用')


def in_list(column, values):
    return f"{column} IN ({','.join('?' for _ in values)})"


def contains_any(columns, words):
    return '(' + ' OR '.join(f"instr(coalesce({column},''), ?) > 0"
                            for column in columns for _ in words) + ')'


def matching_source(args):
    terms, params = [], []
    for column, values in (('s.pool', args.pool), ('s.year', args.year)):
        if values:
            terms.append(in_list(column, values))
            params.extend(values)
    for operator, year in (('>=', args.year_min), ('<=', args.year_max)):
        if year is not None:
            terms.append(f's.year {operator} ?')
            params.append(year)
    for column, words in (('s.region', args.region), ('s.source_file', args.source_kw)):
        if words:
            terms.append(contains_any((column,), words))
            params.extend(words)
    return ' AND '.join(terms), params


def source_filters(args, add):
    match, params = matching_source(args)
    source = 'SELECT 1 FROM question_sources s WHERE s.question_id=q.id'
    if match:
        # Keep this as a correlated predicate so SQLite can test it before loading profiles.
        add('EXISTS (' + source + ' AND ' + match + ') = 1', *params)
    if args.exclude_source:
        # Keep a question if any of its sources escapes the exclusion, even when
        # that source did not satisfy the positive source filters. Sourceless items
        # survive as well. Only questions whose every source matches are excluded.
        excluded = contains_any(('s.source_file',), args.exclude_source)
        unexcluded = f'EXISTS ({source} AND NOT {excluded})'
        add(unexcluded + ' = 1' if match else f'(NOT EXISTS ({source}) OR {unexcluded})',
            *args.exclude_source)


def resolve_terms(db, args, has_concepts):
    requested = [(dimension, term) for dimension in TERM_FILTERS
                 for term in getattr(args, dimension) or []]
    if not requested:
        return []
    if not has_concepts:
        raise ValueError('当前库尚无受控词表，请先执行 build_concepts.py --sync-vocab')
    from build_concepts import normalize

    labels = defaultdict(dict)
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    for row in cursor.execute('SELECT id,name,dimension,aliases_json FROM concepts'):
        for label in (row['id'], row['name'], *json.loads(row['aliases_json'])):
            labels[normalize(label)][row['id']] = row
    resolved = []
    for dimension, text in requested:
        key = normalize(text)
        exact = list(labels.get(key, {}).values())
        preferred = [row for row in exact if row['dimension'] == dimension]
        candidates = preferred or exact
        if len(candidates) == 1:
            match = candidates[0]
            if dimension not in ('term', match['dimension']):
                print(f"提示：--{dimension} {text!r} 已改用 --{match['dimension']} {match['name']}（{match['id']}）",
                      file=sys.stderr)
            resolved.append(match['id'])
            continue
        if not candidates:
            nearby = [label for label in labels if key and (key in label or label in key)]
            nearby = nearby or get_close_matches(key, labels, n=10, cutoff=0.45)
            candidates = list({row['id']: row for label in nearby for row in labels[label].values()}.values())
        hint = '、'.join(f"{row['name']}（{row['id']}，{row['dimension']}）" for row in candidates[:5])
        problem = '有歧义' if exact else '无法解析'
        raise ValueError(f'--{dimension} {text!r} {problem}，候选：{hint or "无"}')
    return list(dict.fromkeys(resolved))


def allowed_topics(args, taxonomy):
    if args.up_to is None and not args.allowed_topic:
        return None
    codes = sorted((x['code'] for x in taxonomy['topics']), key=lambda code: int(code[1:]))
    lookup = {name: x['code'] for x in taxonomy['topics'] for name in (x['code'], x['name'])}

    def resolve(value):
        code = lookup.get(value.strip()) or lookup.get(value.strip().upper())
        if code is None:
            raise ValueError(f'未知进度板块 {value!r}，请使用 P1–P17 或板块全名')
        return code

    if args.up_to is not None:
        return codes[:codes.index(resolve(args.up_to)) + 1]
    selected = {resolve(value) for value in args.allowed_topic}
    return [code for code in codes if code in selected]


SPEC_DEFAULTS = dict(scope_mode='strict', sort='relevance', seed=None, limit=20, offset=0)
SPEC_CHOICES = dict(scope_mode=SCOPE_MODES, sort=tuple(SORTS), role=ROLES,
                    context_role=CONTEXT_ROLES, review_status=REVIEW_STATUSES, has_images=IMAGE_OPTIONS)
SPEC_TEXT = ('up_to', 'keyword', 'skill', 'semantic', 'teaching', 'taught_through')
SPEC_INTS = ('seed', 'limit', 'offset', 'year_min', 'year_max', *SCORE_FILTERS)
SPEC_REPEATABLE = (*TERM_FILTERS, 'topic', 'exclude_topic', 'id', 'tag', 'pool', 'year',
                   'region', 'source_kw', 'exclude_source', 'exclude_keyword')
SPEC_ALIASES = dict(type='question_types', level='levels', allowed_topic='allowed_topics')
SPEC_LISTS = ('question_types', 'levels', 'allowed_topics', *SPEC_REPEATABLE)
SPEC_FIELDS = {'teaching_scope', *SPEC_CHOICES, *SPEC_TEXT, *SPEC_INTS, *SPEC_LISTS}


def _spec_value(field, value):
    if field == 'year' or field in SPEC_INTS:
        if type(value) is not int:
            raise ValueError(f'{field} 须为整数')
        if field in SCORE_FILTERS and value not in range(4):
            raise ValueError(f'{field} 须在 0–3 之间')
        if field != 'seed' and not -(2**63) <= value < 2**63:
            raise ValueError(f'{field} 超出 SQLite 整数范围')
    elif field == 'has_images' and type(value) is bool:
        return 'true' if value else 'false'
    elif not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} 须为非空字符串')
    choices = QUESTION_TYPES if field == 'question_types' else SPEC_CHOICES.get(field)
    if choices and value not in choices:
        raise ValueError(f'{field} 值无效：{value!r}，可选 {"、".join(choices)}')
    if field == 'has_images':
        return 'true' if value in ('true', 'yes') else 'false'
    return value


def _has_concept_tables(conn):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='concepts'").fetchone() is not None


def explicit_topics(progress, requested):
    """Teachers may declare unknown topics, but cannot override recorded exclusions."""
    denied = {row['topic_code'] for row in progress.get('progress', ()) if row['status'] == 'not_taught'}
    return [topic for topic in requested if topic not in denied]


def _query_scope(conn, args, allowed):
    teaching = getattr(args, 'teaching', None)
    through = getattr(args, 'taught_through', None)
    structured = getattr(args, 'teaching_scope', None)
    need_plan = any(v is not None for v in (teaching, through, structured))
    student = getattr(args, 'student', None)
    if student is not None and (need_plan or not args.all_status):
        # Legacy history-only banks have no progress records. A request for
        # teaching limits still needs explicit scope when the profile is empty.
        if need_plan or (conn.execute("SELECT 1 FROM sqlite_schema WHERE name='student_progress'").fetchone()
                         and conn.execute('SELECT 1 FROM student_progress LIMIT 1').fetchone()):
            from student_performance import progress_scope

            progress = progress_scope(conn, student)
            if allowed is not None:
                allowed = explicit_topics(progress, allowed)
            elif need_plan or progress.get('progress'):
                allowed = progress['allowed_topics']
    if not need_plan:
        return allowed, None
    from teaching_scope import resolve_teaching

    plan = resolve_teaching(conn, teaching, through, allowed_topics=allowed, teaching_scope=structured)
    return plan['allowed_topics'], plan


def resolve_query_spec(raw_spec, *, rubric_version, conn):
    """Validate pack filters and freeze the resolved vocabulary, scope and rubric.

    question_types, levels and allowed_topics are lists. Repeatable CLI filters
    accept a scalar or a list. type, level and allowed_topic also accept either
    form as aliases. Absent scope is None, while an explicit allowed_topics=[]
    applies an empty scope. Pack-level scope and history policy belong to the caller.
    """
    if not isinstance(raw_spec, dict):
        raise ValueError('查询规格须为 JSON 对象')
    if rubric_version not in VERSIONS:
        raise ValueError(f'rubric_version 无效：{rubric_version!r}')

    options = {}
    for name, value in raw_spec.items():
        field = SPEC_ALIASES.get(name, name)
        if field not in SPEC_FIELDS:
            raise ValueError(f'未知查询字段 {name!r}')
        if field in options:
            raise ValueError(f'{field} 重复指定，请只使用一个字段名')
        if field == 'teaching_scope':
            if not isinstance(value, dict):
                raise ValueError('teaching_scope 须为 JSON 对象')
            options[field] = value
        elif field in SPEC_LISTS:
            if not isinstance(value, list):
                if name not in SPEC_ALIASES and field not in SPEC_REPEATABLE:
                    raise ValueError(f'{name} 须为列表')
                value = [value]
            if not value and field != 'allowed_topics':
                raise ValueError(f'{name} 须为非空列表')
            values = [_spec_value(field, item) for item in value]
            if field == 'levels':
                try:
                    values = [level for item in values for level in level_range(item)]
                except argparse.ArgumentTypeError as exc:
                    raise ValueError(f'{name}: {exc}') from exc
            options[field] = list(dict.fromkeys(values))
        else:
            options[field] = _spec_value(field, value)

    spec = {**SPEC_DEFAULTS, **options}
    args = argparse.Namespace(**dict.fromkeys((*TERM_FILTERS, 'role', 'year_min', 'year_max')))
    vars(args).update(spec, json=True, with_meta=True)
    _validate_query_options(args)
    taxonomy = config()
    up_to = spec.pop('up_to', None)
    explicit = spec.get('allowed_topics')
    allowed = None if explicit is None else (
        allowed_topics(argparse.Namespace(up_to=None, allowed_topic=explicit), taxonomy) or [])
    if up_to is not None:
        prefix = allowed_topics(argparse.Namespace(up_to=up_to, allowed_topic=None), taxonomy)
        if allowed is not None and allowed != prefix:
            raise ValueError('up_to 与 allowed_topics 指定的范围冲突')
        allowed = prefix
    for field in ('topic', 'exclude_topic'):
        if field in spec:
            spec[field] = allowed_topics(argparse.Namespace(up_to=None, allowed_topic=spec[field]), taxonomy)
    for field in TERM_FILTERS:
        spec.pop(field, None)
    allowed, plan = _query_scope(conn, args, allowed)
    if plan is not None:
        spec.update(teaching_plan=plan, scope_mode='strict')
    return dict(spec, rubric_version=rubric_version, allowed_topics=allowed,
                controlled_term_ids=resolve_terms(conn, args, _has_concept_tables(conn)))


WHOLE_PROFILE_COLUMNS = PROFILE_COLUMNS[1:]


def filters(args, controlled, rubric_version, *, strict_profile=False, used_families=()):
    terms = []
    params = [args.part or '', rubric_version]

    def add(clause, *values):
        bindings = iter(range(len(params) + 1, len(params) + len(values) + 1))
        terms.append(re.sub(r'\?', lambda _: f'?{next(bindings)}', clause))
        params.extend(values)

    if not args.all_status:
        add("q.status='ready'")
        add(RATED_SQL)
        if args.part:
            add("""EXISTS (SELECT 1 FROM question_profiles whole
                 WHERE whole.question_id=q.id AND whole.part_id=''
                   AND whole.rubric_version=?
                   AND whole.overall_level IN ('L1','L2','L3','L4','L5'))""", rubric_version)
    roles = (args.role,) if args.role and args.role != 'any' else ()
    role_filter = ' AND ' + in_list('qc.role', roles) if roles else ''
    for ident in controlled:
        add('EXISTS (SELECT 1 FROM question_concepts qc WHERE qc.question_id=q.id '
            f'AND qc.concept_id=?{role_filter}) = 1', ident, *roles)
    if controlled and args.role is None:
        add("EXISTS (SELECT 1 FROM question_concepts qc WHERE qc.question_id=q.id AND qc.role='primary' "
            f'AND {in_list("qc.concept_id", controlled)}) = 1', *controlled)
    source_filters(args, add)
    if args.topic or args.exclude_topic:
        names = {t['name']: t['code'] for t in config()['topics']}
        for values, negate in ((args.topic, False), (args.exclude_topic, True)):
            if values:
                codes = list(dict.fromkeys(names.get(value, value) for value in values))
                add(('NOT ' if negate else '') + in_list('q.topic_code', codes), *codes)
    for options, columns, negate in (
        (args.id, ('q.id',), False),
        (args.level, ('p.overall_level',), False),
        ([args.type] if args.type is not None else getattr(args, 'question_types', None),
         ('q.question_type',), False),
    ):
        if options:
            clause = '(' + ' OR '.join(in_list(column, options) for column in columns) + ')'
            add(('NOT ' if negate else '') + clause, *(options * len(columns)))
    for value, clause in (
        (args.info_min,'p.info>=?'),(args.insight_min,'p.insight>=?'),
        (args.integration_min,'p.integration>=?'),(args.exec_max,'p.execution<=?'),
        (args.math_max,'p.math_load<=?'),(args.reasoning_max,'p.reasoning_load<=?'),
        (args.context_role,'p.context_role=?'),(args.review_status,'p.review_status=?'),
    ):
        if value is not None:
            add(clause, value)
    if args.has_images is not None:
        add('q.has_images=?', int(args.has_images in ('true', 'yes')))
    if args.part:
        add('p.question_id IS NOT NULL')
    recall = [(clause, value) for clause, value in
              ((KEYWORD_MATCH, args.keyword), (SKILL_MATCH, args.skill)) if value]
    if recall:
        add('(' + ' OR '.join(clause for clause, _ in recall) + ')', *(value for _, value in recall))
    if args.exclude_keyword:
        columns = (*TEXT_FIELDS, 'p.skill_tags_json')
        add('NOT ' + contains_any(columns, args.exclude_keyword), *(args.exclude_keyword * len(columns)))
    for tag in args.tag or []:
        add('(? IN (SELECT value FROM json_each(p.skill_tags_json)) OR '
            '? IN (SELECT value FROM json_each(p.derived_tags_json)))', tag, tag)
    if used_families:
        add('q.family_id NOT IN (SELECT value FROM json_each(?))', json.dumps(sorted(used_families)))
    if strict_profile:
        add('bank_valid_whole_profile(' + ','.join(f'p.{field}' for field in WHOLE_PROFILE_COLUMNS) + ')')
    return (' WHERE ' + ' AND '.join(terms) if terms else ''), params


PROFILE_JOIN = (
    'LEFT JOIN question_profiles p ON p.question_id=q.id AND p.part_id=?1 AND p.rubric_version=?2'
)


def scope_bucket(params, allowed, has_concepts):
    params.append(json.dumps(allowed))
    topics = f'(SELECT value FROM json_each(?{len(params)}))'
    main_out = f'q.topic_code NOT IN {topics}'
    if not has_concepts:
        return f'CASE WHEN {main_out} THEN 1 ELSE 2 END'
    links = '''FROM question_concepts qc JOIN concepts c ON c.id=qc.concept_id
               WHERE qc.question_id=q.id'''
    outside = f"(c.dimension='concept' AND coalesce(c.curriculum_topic,c.topic_code,'') NOT IN {topics})"
    # Only the teaching stages, never a model's default category, imply a chapter.
    stages = ROOT / 'config/teaching_stages.json'
    if stages.is_file():
        excluded = [term for chapter in json.loads(stages.read_text(encoding='utf-8'))['topics']
                    if chapter['topic'] not in allowed for stage in chapter['stages'] for term in stage['terms']]
        if excluded:
            params.append(json.dumps(excluded))
            outside += f" OR (c.dimension='model' AND c.id IN (SELECT value FROM json_each(?{len(params)})))"
    required = 'json_each(cs.required_topics_json)'
    return f"""CASE
        WHEN {main_out} AND (q.topic_code<>'P17' OR (
            NOT EXISTS (SELECT 1 {links} AND c.dimension='concept' AND c.topic_code='P17')
            AND NOT EXISTS (SELECT 1 FROM {required})
        )) THEN 1
        WHEN EXISTS (SELECT 1 FROM {required} WHERE type<>'text' OR value NOT IN {topics}) THEN 1
        WHEN EXISTS (SELECT 1 {links} AND ({outside})) THEN 1
        WHEN cs.scope_status='complete' THEN 0
        ELSE 2 END"""


def current_question_scopes(db, question_ids, allowed):
    """Read publication state and scope for just the selected IDs, independent of profiles."""
    has_concepts = _has_concept_tables(db)
    params = [json.dumps(question_ids)]
    bucket = scope_bucket(params, allowed, has_concepts)
    scope_join = ('LEFT JOIN question_concept_scopes cs ON cs.question_id=q.id' if has_concepts else '')
    return {ident: (status, family, scope) for ident, status, family, scope in db.execute(f'''
        SELECT q.id, q.status, q.family_id, {bucket}
        FROM json_each(?1) requested CROSS JOIN questions q ON q.id=requested.value
        {scope_join}
    ''', params)}


def semantic_candidates(scores, needed):
    """Retain every tie at the cutoff. Unmatched questions score zero."""
    if needed <= 0 or len(scores) < needed:
        return []
    values = sorted(scores.values(), reverse=True)
    cutoff = values[min(len(values), max(needed * 2, 32)) - 1]
    return [ident for ident, score in scores.items() if score >= cutoff and score > 0]


def page_sql(args, base, params, scope, semantic=False, *, paginate=True, count_base=None):
    sort = args.sort
    columns = ['q.id', 'q.family_id']
    candidate_id = 'candidates.id' if scope else 'q.id'
    sort_columns = [f'bank_shuffle({candidate_id}) AS shuffle']
    if sort in ('relevance', 'year_desc'):
        sort_columns.append(
            f'(SELECT max(s.year) FROM question_sources s WHERE s.question_id={candidate_id}) AS sort_year')
    if sort in ('level_asc', 'level_desc'):
        columns.append('p.overall_level AS sort_level')
    if sort == 'relevance':
        weights = []
        keyword, skill = args.keyword, args.skill
        if keyword is None and skill is None and getattr(args, 'semantic', None) is None:
            # A narrower teaching alias may rank a broad match, never filter it.
            keyword = skill = (getattr(args, 'teaching_plan', None) or {}).get('alias_hint')
        if skill:
            params.append(skill)
            weights.append(f"WHEN {SKILL_MATCH.replace('?', f'?{len(params)}')} THEN 4")
        if keyword:
            params.append(keyword)
            marker = f'?{len(params)}'
            weights.extend(f"WHEN instr({column}, {marker}) > 0 THEN {weight}"
                           for column, weight in zip(reversed(TEXT_FIELDS), (3, 2, 1)))
        columns.append(('CASE ' + ' '.join(weights) + ' ELSE 0 END' if weights else '0') + ' AS relevance')

    if semantic:
        sort_columns.append(f'bank_semantic({candidate_id}) AS semantic_score')
    order = ', '.join(filter(None, ('semantic_score DESC' if semantic else '', SORTS[sort], 'shuffle', 'id')))
    # The same order chooses the first eligible family member and orders every page.
    ranked = '''
        , ranked AS (
            SELECT *, row_number() OVER (PARTITION BY family_id ORDER BY {order}) AS family_rank
            FROM eligible
        )
    '''.format(order=order) if args.unique_family else ''
    selection = 'ranked WHERE family_rank=1' if args.unique_family else 'eligible'
    # Reuse the filtered set for the total and page, including an empty page.
    with_total = args.with_meta or not args.json
    count = 'DISTINCT family_id' if args.unique_family else '*'
    materialized = 'MATERIALIZED ' if with_total else ''
    summary_columns = ''
    summary_select = ''
    count_expression = f'count({count})'
    count_from = 'eligible'
    if scope:
        columns.append(f'{scope} AS scope_bucket')
        gate = 'scope_bucket=0' if args.scope_mode == 'strict' else 'scope_bucket<>1'
        first = (f"candidates AS {materialized}(SELECT {', '.join(columns)} {base}), "
                 f"eligible AS (SELECT candidates.*, {', '.join(sort_columns)} FROM candidates WHERE {gate})")
        count_expression += f' FILTER (WHERE {gate})'
        count_from = 'candidates'
        if args.with_meta:
            summary_columns = f""",
                count(*) FILTER (WHERE {gate}) AS scope_eligible,
                count(*) FILTER (WHERE scope_bucket=1) AS scope_out_of_scope,
                count(*) FILTER (WHERE scope_bucket=2) AS scope_unverified"""
            summary_select = 'scope_eligible,scope_out_of_scope,scope_unverified, '
            if getattr(args, 'teaching_plan', None) is not None:
                summary_columns += """,
                    (SELECT json_group_array(id) FROM (
                        SELECT id FROM candidates WHERE scope_bucket=2 ORDER BY id LIMIT 5
                    )) AS review_ids"""
                summary_select += 'review_ids, '
    else:
        first = f"eligible AS {materialized}(SELECT {', '.join(columns + sort_columns)} {base})"
    if count_base is not None:
        # The shortlist affects ordering only. Count against all eligible questions.
        count_from = f'(SELECT q.family_id {count_base})'
    if semantic and args.with_meta:
        summary_columns += f', (SELECT count({count}) FROM eligible WHERE semantic_score>0) AS semantic_matches'
        summary_select += 'semantic_matches, '
    total = (f', totals AS (SELECT {count_expression} AS total{summary_columns} FROM {count_from})'
             if with_total else '')
    from_page = 'totals LEFT JOIN page ON 1' if with_total else 'page'
    if getattr(args, 'identities_only', False):
        fields = 'page.id, page.family_id'
    else:
        fields = f'q.*, {PROFILE_FIELDS}'
        from_page += f" {'LEFT ' if with_total else ''}JOIN questions q USING(id) {PROFILE_JOIN}"
    # Explicit placeholders keep binding order independent of SELECT expressions.
    pagination = f' LIMIT ?{len(params)+1} OFFSET ?{len(params)+2}' if paginate else ''
    return f'''
        WITH {first}
        {ranked}{total},
        page AS (
            SELECT * FROM {selection} ORDER BY {order}{pagination}
        )
        SELECT {'total, ' if with_total else ''}{summary_select}{fields} FROM {from_page} ORDER BY {order}
    '''


def source_summary(rows):
    return dict(pools=sorted({row['pool'] for row in rows}),
                latest_year=max((row['year'] for row in rows if row['year'] is not None), default=None),
                regions=sorted({row['region'] for row in rows if row['region'] is not None}),
                sample_source=rows[0]['source_file'] if rows else '')


def hydrate_page(db, rows, has_concepts, *, include_required_topics=False, source_match=('', ())):
    if not rows:
        return
    ids = json.dumps([row['id'] for row in rows])
    page = '(SELECT value FROM json_each(?))'
    sources = defaultdict(list)
    match, params = source_match
    for row in db.execute(f'''
        SELECT question_id, pool, year, region, source_file, source_question_no,
               ({match or '0'}) AS matched FROM question_sources s
        WHERE question_id IN {page} ORDER BY question_id, pool, source_file, source_position
    ''', (*params, ids)):
        sources[row['question_id']].append(row)
    concepts, scopes = defaultdict(list), {}
    if has_concepts:
        for row in db.execute(f'''
            SELECT qc.question_id, c.id, c.name, c.dimension, qc.role, qc.confidence
            FROM question_concepts qc JOIN concepts c ON c.id=qc.concept_id
            WHERE qc.question_id IN {page} ORDER BY qc.question_id,c.dimension,c.id
        ''', (ids,)):
            item = dict(row)
            concepts[item.pop('question_id')].append(item)
        columns = 'scope_status,required_topics_json' if include_required_topics else 'scope_status'
        scopes = {row[0]: row[1:] for row in db.execute(f'''
            SELECT question_id,{columns} FROM question_concept_scopes WHERE question_id IN {page}
        ''', (ids,))}
    for row in rows:
        ident = row['id']
        row['sources'] = source_summary(sources[ident])
        if match:
            row['matched_sources'] = [
                {key: source[key] for key in ('pool', 'year', 'region', 'source_file', 'source_question_no')}
                for source in sources[ident] if source['matched']]
        row['concepts'] = concepts[ident]
        scope = scopes.get(ident)
        row['scope_status'] = scope[0] if scope else 'unverified'
        if include_required_topics:
            row['required_topics'] = json.loads(scope[1]) if scope else []


def query(db, args, *, semantic_meta=None, rubric_version=None):
    taxonomy = config()
    has_concepts = _has_concept_tables(db)
    controlled = resolve_terms(db, args, has_concepts)
    allowed = allowed_topics(args, taxonomy)
    allowed, plan = _query_scope(db, args, allowed)
    if plan is not None:
        args = argparse.Namespace(**vars(args), teaching_plan=plan)
        args.with_meta = args.with_meta or not args.json
    if rubric_version is None:
        rubric_version = get_active_rubric_version(db)
    _, used_families = used_questions(db, args.student) if args.student is not None else ((), ())
    return _query(db, args, rubric_version, controlled, allowed, has_concepts,
                  semantic_meta=semantic_meta, used_families=used_families)


def _reviewed_page(db, ordered, args, allowed, plan):
    """Walk the same ranking before family selection. Only passing IDs consume offsets or families."""
    from itertools import islice
    from question_qa import check_questions

    selected, seen = [], set()
    needed = args.offset + args.limit
    size = min(needed, sys.maxsize)
    while batch := list(islice(ordered, size)):
        if len(batch) < size and len(selected) + len(batch) <= args.offset:
            return []
        before = len(selected)
        ids = [ident for ident, family in batch if family not in seen]
        registered = db.execute("""SELECT question_id FROM question_qa
                                   WHERE question_id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),))
        decisions = check_questions(db, [r[0] for r in registered], allowed_topics=allowed, teaching_plan=plan)
        for ident, family in batch:
            if family in seen or (ident in decisions and decisions[ident]['bucket']):
                continue
            if args.unique_family:
                seen.add(family)
            selected.append(ident)
            if len(selected) == needed:
                return selected[args.offset:]
        # Grow only on a run of rejected or duplicate candidates.
        size = min(512, size * 2 if len(selected) == before else needed - len(selected))
    return selected[args.offset:]


def _query(db, args, rubric_version, controlled, allowed, has_concepts, *, semantic_meta=None,
           paginate=True, strict_profile=False, question_ids=None, used_families=()):
    plan = getattr(args, 'teaching_plan', None)
    if plan is not None:
        args.scope_mode = 'strict'
    if allowed is not None and question_ids is None:
        # A broad scope scan revisits SQLite pages for the known links and latest sources.
        db.execute('PRAGMA cache_size=-16384')
    if strict_profile:
        def valid_profile(*values):
            try:
                validate_whole_profile(dict(zip(WHOLE_PROFILE_COLUMNS, values)), expected_version=rubric_version)
            except ProfileError:
                return 0
            return 1

        db.create_function('bank_valid_whole_profile', len(WHOLE_PROFILE_COLUMNS), valid_profile,
                           deterministic=True)
    where, params = filters(args, controlled, rubric_version, strict_profile=strict_profile,
                            used_families=used_families)
    scope_join = (' LEFT JOIN question_concept_scopes cs ON cs.question_id=q.id'
                  if allowed is not None and has_concepts else '')
    candidates = 'questions q'
    if question_ids is not None:
        # Drive a targeted check from its IDs so SQLite need not walk the ready index.
        params.append(json.dumps(question_ids))
        candidates = (f'json_each(?{len(params)}) requested '
                      'CROSS JOIN questions q ON q.id=requested.value')
    # Counts and review examples cover every matching registered ID, including off-page failures.
    reviews = not args.all_status and db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_qa'").fetchone()
    page_reviews = reviews and paginate and args.json and not args.with_meta
    if reviews and not page_reviews:
        from question_qa import check_questions

        registered = db.execute(f"""SELECT q.id FROM {candidates} {PROFILE_JOIN}{scope_join}{where}
                                   AND q.id IN (SELECT question_id FROM question_qa)""", params)
        decisions = check_questions(db, [r[0] for r in registered], allowed_topics=allowed, teaching_plan=plan)
        blocked = sorted(i for i, result in decisions.items() if result['bucket'])
        if blocked:
            params.append(json.dumps(blocked))
            where += f' AND q.id NOT IN (SELECT value FROM json_each(?{len(params)}))'
            if semantic_meta is not None and (args.with_meta or not args.json):
                examples = blocked if question_ids is not None else blocked[:5]
                semantic_meta['question_qa'] = dict(
                    excluded=len(blocked), examples=[dict(question_id=i, **decisions[i]) for i in examples])
    base = f'FROM {candidates} {PROFILE_JOIN}{scope_join}{where}'
    scope = scope_bucket(params, allowed, has_concepts) if allowed is not None else None
    if plan is not None:
        from teaching_scope import teaching_bucket

        scope = teaching_bucket(db, params, scope, plan)
    salt = b'bank-order:'
    if args.sort == 'random':
        seed = args.seed if args.seed is not None else random.getrandbits(64)
        salt = f'random:{seed}:'.encode()
    db.create_function('bank_shuffle', 1,
                       lambda ident: hashlib.blake2b(salt + ident.encode(), digest_size=8).digest(),
                       deterministic=True)
    # Semantic scoring only changes ordering. A targeted eligibility check can
    # use the caller's ID order and skip reading the semantic corpus.
    description = getattr(args, 'semantic', None) if question_ids is None else None
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    scores = None
    if description is not None:
        from build_semantic_index import semantic_scores

        scores = semantic_scores(cursor, description, has_concepts, rubric_version=rubric_version)
        if scores is not None:
            db.create_function('bank_semantic', 1, lambda ident: scores.get(ident, 0.0), deterministic=True)

    def ranked(source, bindings):
        ranking = argparse.Namespace(**(vars(args) | dict(unique_family=False, identities_only=True)))
        statement = page_sql(ranking, source, bindings, scope, semantic=scores is not None, paginate=False)
        yield from cursor.execute(statement, bindings)

    def fetch(source, bindings, count_base=None):
        statement = page_sql(args, source, bindings, scope, semantic=scores is not None,
                             paginate=paginate, count_base=count_base)
        if paginate:
            bindings.extend((args.limit, args.offset))
        return cursor.execute(statement, bindings)

    # Compute secondary sort keys (year, deterministic tie-breaker) only for the
    # top semantic hits. If filters or deduplication leave a gap, use the full query.
    results = None
    if scores and paginate and not args.with_meta and (args.json or not scope):
        ids = semantic_candidates(scores, args.offset + args.limit)
        if ids:
            bindings = [*params, json.dumps(ids)]
            source = (f'FROM json_each(?{len(bindings)}) hits CROSS JOIN questions q ON q.id=hits.value '
                      f'{PROFILE_JOIN}{scope_join}{where}')
            if page_reviews:
                from itertools import chain

                # All cutoff ties are in the prefix. Continue with lower scores only if needed.
                tail = base + f' AND q.id NOT IN (SELECT value FROM json_each(?{len(bindings)}))'
                results = chain(ranked(source, bindings.copy()), ranked(tail, bindings))
            else:
                page = fetch(source, bindings, None if args.json else base).fetchall()
                if len(page) == args.limit and page and page[0]['id'] is not None:
                    results = page
    rows = []
    total = None
    summary = None
    review_ids = None
    semantic_matches = None
    if page_reviews:
        ordered = results if results is not None else ranked(base, params)
        ids = _reviewed_page(db, ordered, args, allowed, plan)
        results = cursor.execute(f"""SELECT q.*, {PROFILE_FIELDS} FROM json_each(?3) hits
                                     CROSS JOIN questions q ON q.id=hits.value {PROFILE_JOIN}
                                     ORDER BY hits.key""", (*params[:2], json.dumps(ids)))
    elif results is None:
        results = fetch(base, params)
    for result in results:
        row = dict(result)
        total = row.pop('total', None)
        if scores is not None and args.with_meta:
            semantic_matches = row.pop('semantic_matches')
        if scope and args.with_meta:
            summary = {key: row.pop('scope_'+key) for key in ('eligible', 'out_of_scope', 'unverified')}
            if plan is not None:
                review_ids = row.pop('review_ids')
        if row['id'] is not None:
            rows.append(row)
    if args.json and not getattr(args, 'identities_only', False):
        hydrate_page(cursor, rows, has_concepts, include_required_topics=strict_profile,
                     source_match=matching_source(args))
    if semantic_meta is not None and semantic_matches is not None:
        semantic_meta['semantic_matches'] = semantic_matches
    if semantic_meta is not None and review_ids is not None:
        from teaching_scope import explain_questions

        ids = json.loads(review_ids)
        reasons = explain_questions(db, plan, ids) if ids else {}
        fields = ('summary', 'targets', 'target_topics', 'allowed_topics', 'limits',
                  'inferred', 'conflicts', 'unresolved', 'alias_hint')
        teaching = {key: plan[key] for key in fields if key in plan}
        teaching.update(review_count=summary['unverified'],
                        review_examples=[dict(id=i, reason=reasons[i]['reason']) for i in ids])
        semantic_meta['teaching'] = teaching
    return total, rows, summary


def _select_spec(conn, spec, *, paginate, choose_family_representative, question_ids=None, identities_only=False):
    args = argparse.Namespace(**dict.fromkeys(SPEC_FIELDS))
    vars(args).update(spec, type=None, level=spec.get('levels'), json=True, with_meta=True,
                      part='', all_status=False, student=None, unique_family=choose_family_representative,
                      identities_only=identities_only)
    meta = {}
    total, items, summary = _query(
        conn, args, spec['rubric_version'], spec['controlled_term_ids'], spec['allowed_topics'],
        _has_concept_tables(conn), semantic_meta=meta, paginate=paginate,
        strict_profile=True, question_ids=question_ids)
    result = dict(items=items, total=total, scope_summary=summary, **meta)
    if paginate:
        result.update(offset=args.offset, limit=args.limit)
    return result


def select_candidates(conn, spec, *, paginate=True, choose_family_representative=True, identities_only=False):
    """Select ready questions with valid whole profiles at the resolved version.

    items use the query JSON fields and include required_topics for scope snapshots.
    identities_only returns just id and family_id without changing eligibility or order.
    With choose_family_representative, keep the first eligible member per family.
    total counts that selected set before paging; scope_summary counts before
    family selection (or is None without a scope). paginate=False ignores offset
    and limit and returns the full selected set in query order.
    """
    return _select_spec(conn, spec, paginate=paginate, identities_only=identities_only,
                        choose_family_representative=choose_family_representative)


def check_selected_questions(conn, spec, question_ids):
    """Check the requested IDs against the same hard filters in input order.

    missing contains IDs absent from the bank or failing any filter. Repeated
    IDs are reported once. Pack-level history and reuse checks are caller-owned.
    """
    if not isinstance(question_ids, (list, tuple)):
        raise ValueError('question_ids 须为题目 ID 列表')
    ids = list(dict.fromkeys(_spec_value('id', ident) for ident in question_ids))
    if not ids:
        return dict(items=[], missing=[])
    result = _select_spec(conn, spec, paginate=False, choose_family_representative=False,
                          question_ids=ids)
    found = {item['id']: item for item in result['items']}
    checked = dict(items=[found[ident] for ident in ids if ident in found],
                   missing=[ident for ident in ids if ident not in found])
    if 'question_qa' in result:
        checked['question_qa'] = result['question_qa']
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sample', action='store_true', help='只读内置高考真题库，不使用本地学情')
    args = parse_args(ap=parser)
    if args.sample and args.student is not None:
        parser.error('--sample 不能读取学生历史，请去掉 --student')
    meta = {}
    with closing(connect(readonly=True, root=SAMPLE_ROOT if args.sample else None)) as db:
        db.execute('BEGIN')
        try:
            total, rows, summary = query(db, args, semantic_meta=meta)
        except ValueError as exc:
            parser.error(str(exc))
    if args.json:
        payload = dict(total=total, offset=args.offset, limit=args.limit, items=rows) if args.with_meta else rows
        if summary is not None:
            payload['scope_summary'] = summary
        if meta:
            payload.update(meta)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    count_line = f'共命中 {total} 题，当前返回 {len(rows)} 题（offset={args.offset}）'
    if 'question_qa' in meta:
        print(f"另有 {meta['question_qa']['excluded']} 题未通过题目核查，未计入。")
    if 'teaching' in meta:
        print(count_line)
        teaching = meta['teaching']
        print(teaching['summary'])
        names = {row['code']: row['name'] for row in config()['topics']}
        if teaching['allowed_topics']:
            print('允许范围为' + '、'.join(names[t] for t in teaching['allowed_topics']))
        for conflict in teaching['conflicts']:
            print(conflict)
        if teaching.get('unresolved'):
            print('请先确认训练目标和已授范围。')
        if teaching['review_count']:
            print(f"另有 {teaching['review_count']} 题待复核，未计入，可按需核查。")
    for r in rows:
        print(f"{r['id']}  {r['topic_code']} {r['topic_name']} · {r['question_type']} · {r['status']}")
        print('  '+r['stem_text'][:120].replace('\n',' '))
        if r['info'] is not None:
            print(f"  {r['rubric_version']} · 提取 {r['info']} / 破题 {r['insight']} / 整合 {r['integration']}"
                  f" / 执行 {r['execution']}（推理 {r['reasoning_load']}，数学 {r['math_load']}）")
            print(f"  事实 {r['facts']}\n  破题 {r['key_move']}\n  提示后 {r['after_hint']}")
    if 'teaching' not in meta:
        print(count_line)


if __name__ == '__main__':
    main()

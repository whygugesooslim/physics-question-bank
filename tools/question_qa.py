"""Sparse physics reviews for the current card, shared by selection, locking and adoption."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

import card_store
from card_content import (all_runs, block_text, figures, has_content, has_prompt,
                          missing_figure_reference, prompt_blocks)
from concept_checks import substantive, unit_ids
from init_db import bank_root, config, connect
from pack_lock import PackError, _card_material, canonical_json, digest


TABLE = """CREATE TABLE IF NOT EXISTS question_qa (
    question_id TEXT PRIMARY KEY REFERENCES questions(id),
    review_hash TEXT NOT NULL, review_json TEXT NOT NULL CHECK(json_valid(review_json))
) WITHOUT ROWID"""
VERDICTS = ('ok', 'wrong', 'disputed')
ASPECTS = {'conditions': '共用条件或题设', 'answer': '标准答案', 'solution': '解析'}
FIELDS = {'question_id', 'material_hash', 'reviewer', 'checks'}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'重复字段或核查单元：{key}')
        result[key] = value
    return result


def _stored(db, ids):
    if not ids or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_qa'").fetchone():
        return {}
    rows = db.execute("""SELECT question_id,review_hash,review_json FROM question_qa
                         WHERE question_id IN (SELECT value FROM json_each(?))""", (canonical_json(list(ids)),))
    return {ident: (key, raw) for ident, key, raw in rows}


def _unpack(ident, entry):
    key, raw = entry
    record = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(record, dict) or record.get('question_id') != ident or digest(record) != key:
        raise ValueError(f'{ident} 审定记录与摘要不符')
    return record


def material_hash(ident, render_digest, assets):
    return digest([ident, render_digest, assets])


def _material(db, ident, card=None):
    root = bank_root(db, flat_root=card_store.ROOT)
    if root is None:
        raise ValueError('无法确定当前库的题卡目录')
    row = db.execute('SELECT card_relpath FROM questions WHERE id=?', (ident,)).fetchone()
    if not row:
        raise ValueError(f'当前库无此题：{ident}')
    if card is None:
        card = card_store.read_card(ident, row[0], root=root)
    if card['id'] != ident:
        raise ValueError(f'{ident} 题卡身份不符')
    folder = card_store.card_directory(ident, root=root)
    return card, material_hash(ident, *_card_material(card, folder))


def _units(card):
    """Preserve the annotation protocol's labels, including repeated option letters."""
    def labels(section):
        return '\n'.join(str(option['label']) + '. ' for option in section.get('options', ()))

    parts = [dict(part_id=p['part_id'], stem_text=labels(p)) for p in card['parts']]
    ordered = unit_ids(dict(stem_text=labels(card), parts=parts))
    # A part containing choices can have its own assumptions apart from the options.
    units = dict.fromkeys(['common', *ordered, *(str(p['part_id']) for p in parts)])
    # Keep the parent's judgement even when smaller questions are embedded inline.
    parent_id = 'whole' if 'whole' in units else 'common'
    for parent, blocks in [(parent_id, card['stem']), *((str(p['part_id']), p['blocks']) for p in card['parts'])]:
        markers = re.findall(r'[（(]([1-9]\d?)[）)]', '\n'.join(map(block_text, blocks)))
        if '1' in markers and '2' in markers:
            units.update(dict.fromkeys(f'{parent}.{n}' for n in markers))
    return list(units)


def review_template(db, question_id, *, card=None):
    """Prepare a new review; a staged revision can be inspected before switching its DB pointer."""
    card, key = _material(db, question_id, card)
    prior = _stored(db, [question_id]).get(question_id)
    row = dict(question_id=question_id, material_hash=key, base_review_hash=prior[0] if prior else None,
               reviewer='', checks={})
    if prior:
        old = _unpack(question_id, prior)
        if old['material_hash'] == key:
            row.update(old)
    for unit in _units(card):
        row['checks'].setdefault(unit, dict(conditions='', answer='', solution='',
                                             required_topics=[], required_terms=[], evidence=''))
    return row


def _labels(values, allowed):
    return (isinstance(values, list) and all(isinstance(v, str) and v in allowed for v in values)
            and len(set(values)) == len(values))


def _validate(record, card, topics, terms, *, previous=()):
    ident = record['question_id']
    checks = record.get('checks')
    if set(record) != FIELDS or not substantive(record.get('reviewer')) or not isinstance(checks, dict):
        raise ValueError(f'{ident} 缺少审定人、核查内容或字段不符')
    # On a changed card the original labels are preserved only to block use pending re-review.
    if card is None and ('common' not in checks or len(checks) < 2 or not all(checks)):
        raise ValueError(f'{ident} 原审定缺少核查单元')
    units = set(_units(card)) if card is not None else set(checks)
    missing = (units | set(previous)) - checks.keys()
    if missing:
        raise ValueError(f'{ident} 漏核：{"、".join(sorted(missing))}')
    for unit, check in checks.items():
        parent, _, child = unit.rpartition('.')
        if unit not in units and not (parent in units and re.fullmatch(r'[1-9]\d*|[A-Z]', child)):
            raise ValueError(f'{ident} 无法对应核查单元 {unit}')
        if (not isinstance(check, dict) or set(check) != ASPECTS.keys() | {'required_topics', 'required_terms', 'evidence'}
                or any(check[key] not in VERDICTS for key in ASPECTS)
                or not substantive(check['evidence']) or check['evidence'].strip() in ('略', '待补', '待核')
                or not _labels(check['required_topics'], topics)
                or not _labels(check['required_terms'], terms)):
            raise ValueError(f'{ident} {unit} 需明确条件、答案、解析、必需章节与受控词及判断依据')


def _vocab(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='concepts'").fetchone():
        return {}
    return {i: (dim, t) for i, dim, t in db.execute(
        "SELECT id,dimension,coalesce(curriculum_topic,topic_code) FROM concepts")}


def _prepare(db, rows):
    topics = {t['code'] for t in config()['topics']}
    terms = _vocab(db)
    if not rows:
        raise ValueError('空复核批次')
    records = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != FIELDS | {'base_review_hash'}:
            raise ValueError('须使用完整导出记录')
        ident = row['question_id']
        if not isinstance(ident, str) or not card_store.CARD_ID.fullmatch(ident) or ident in records:
            raise ValueError(f'无效或重复的题号：{ident}')
        records[ident] = row
    existing = _stored(db, records)
    changes = []
    for ident, row in records.items():
        card, key = _material(db, ident)
        if row['material_hash'] != key:
            raise ValueError(f'{ident} 材料已变或题号不符，请重新导出复核')
        prior = existing.get(ident)
        old = _unpack(ident, prior) if prior else None
        previous = old['checks'] if old and old['material_hash'] == key else ()
        record = {k: row[k] for k in FIELDS}
        _validate(record, card, topics, terms, previous=previous)
        if record == old:
            continue
        if row['base_review_hash'] != (prior[0] if prior else None):
            raise ValueError(f'{ident} 审定结果已更新，禁止覆盖，请重新导出')
        changes.append((ident, digest(record), canonical_json(record)))
    return changes


def apply_reviews(db, rows):
    """Validate the full batch before writing. The caller commits or rolls back the transaction."""
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    return _write_reviews(db, _prepare(db, list(rows)))


def _write_reviews(db, changes, *, insert_only=False):
    if not db.in_transaction:
        raise ValueError('写入审题记录需要调用方事务')
    if changes:
        from history_migration import backup_database
        from init_db import main_db_path

        # Use the caller's database, after full validation and before any DDL.
        database = main_db_path(db)
        if database is not None:
            backup_database(database)
        db.execute('SAVEPOINT question_qa_batch')
        try:
            db.execute(TABLE)
            sql = 'INSERT INTO question_qa(question_id,review_hash,review_json) VALUES (?,?,?)'
            if not insert_only:
                sql += """ ON CONFLICT(question_id) DO UPDATE SET
                           review_hash=excluded.review_hash,review_json=excluded.review_json"""
            if db.executemany(sql, changes).rowcount != len(changes):
                raise ValueError('审题写入数量不符，已中止')
        except BaseException:
            db.execute('ROLLBACK TO question_qa_batch')
            raise
        finally:
            db.execute('RELEASE question_qa_batch')
    return len(changes)


def _links(db, ident):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_concepts'").fetchone():
        for term, scope in db.execute("""SELECT concept_id,scope FROM question_concepts
                                        WHERE question_id=? AND confidence<>'rule'""", (ident,)):
            yield term, {u.strip() for u in scope.split(',')}


def _equation_clue(run):
    """Only inspect simple equalities in one native equation. Images may be formula previews."""
    if run['kind'] != 'omml' or '=' not in run.get('text', ''):
        return None
    text = ''.join(run['text'].split()).replace('−', '-')
    delta = re.fullmatch(r'Δ([A-Za-z])=([A-Za-z]\d)-([A-Za-z]\d)', text)
    radial = re.fullmatch(r'[FTN][A-Za-z\d]?[-+](m\d?)g=(m\d?)v[A-Za-z\d]?2[A-Za-z]', text)
    if not ((delta and delta[1] in (delta[2][0], delta[3][0]) and delta[2][0] != delta[3][0])
            or (radial and radial[1] != radial[2])):
        return None

    # A flattened power and a subscript can look identical. Confirm the native structure.
    from xml.etree import ElementTree as ET
    try:
        node = ET.fromstring(run.get('xml', ''))
    except ET.ParseError:
        return None
    ns = '{http://schemas.openxmlformats.org/officeDocument/2006/math}'

    def value(elem):
        return ''.join(''.join(t.text or '' for t in elem.iter(ns+'t')).split()).replace('−', '-')

    if value(node) != text:
        return None
    if delta and [value(e) for e in node.iter(ns+'sSub')] == [delta[2], delta[3]]:
        return f'变化量 Δ{delta[1]} 的差式出现 {delta[2]} 和 {delta[3]}，核对原式中两项的量符与下标'
    if (radial and any(value(e) in radial.groups() for e in node.iter(ns+'sSub'))
            and any(value(e) == '2' for n in node.iter(ns+'num') for e in n.iter(ns+'sup'))):
        return f'径向方程的重力项用 {radial[1]}，向心项用 {radial[2]}，核对是否为同一物体的质量'


def _hints(db, card):
    """Triage only the selected card. A clue is not a physics verdict."""
    hints = []

    def flag(units, reason, priority='standard'):
        hints.append(dict(units=units, reason=reason, priority=priority))

    part_ids = {str(p['part_id']) for p in card['parts']}
    parts = [u for u in _units(card) if u.rsplit('.', 1)[-1].isdecimal() or u in part_ids]
    if parts:
        groups = [units for _, units in _links(db, card['id'])]
        missing = [u for u in parts if not any(u in g for g in groups)]
        if missing:
            flag(missing, '未逐问定位，核对这几问独立需要的知识')
        elif card['question_type'] == '实验' and len(parts) > 1:
            independent = [u for u in parts if {u} in groups]
            if independent:
                flag(independent, '核对独立实验技能和随章知识的归属')

    stem = ''.join(map(block_text, card['stem']))
    prompt = ''.join(map(block_text, prompt_blocks(card)))
    solution = ''.join(map(block_text, card['solution']))
    for source, blocks in [('答案', card['answer']), ('解析', card['solution'])]:
        unit = 'common'
        for block in blocks:
            marker = re.match(r'\s*[（(](\d+)[）)]', block_text(block))
            if marker:
                unit = marker[1] if marker[1] in parts else 'common'
            if clue := next(filter(None, map(_equation_clue, all_runs([block]))), None):
                flag([unit], source + '的' + clue, 'focus')
                break
    if ('磁场' in prompt and re.search('轨迹|圆心', solution) and '左手定则' in solution
            and any(figures(card['solution'])) and any(figures(prompt_blocks(card)))
            and not re.search('洛伦兹力.{0,5}向[上下左右]', solution)):
        flag(['common'], '对照题图和解析图，按电荷正负、入射速度和磁场方向核对偏转侧和圆心位置')
    for previous, current in zip(card['parts'], card['parts'][1:]):
        prior = ''.join(map(block_text, previous['blocks'])).strip()
        question = ''.join(map(block_text, current['blocks'])).strip()
        if (question.startswith(('若', '如果', '假如')) and re.search('等温|温度保持不变|温度不变', question)
                and not re.search('初态|初始|原来|恢复|上问|第.{1,4}问|此时|接着|继续|在此基础', question)
                and re.search('升温|降温|加热|冷却|温度.{0,4}(?:升高|降低|下降|上升|变化)', prior)
                and not prior.startswith(('若', '如果', '假如'))):
            flag([str(previous['part_id']), str(current['part_id'])],
                 '前问改变温度，后问要求等温，核对从初态或前问末态出发是否影响得分')
    if parts and '或' not in prompt:
        answer = ''.join(map(block_text, card['answer']))
        alternatives = answer if '或' in answer else solution
        if '或' in alternatives:
            markers = re.findall(r'[（(]([1-9]\d?)[）)]', alternatives.split('或', 1)[0])
            source = '答案' if '或' in answer else '解析'
            where = markers[-1:] if markers and markers[-1] in parts else []
            flag(['common', *where], source + '有分支，追查共用条件和前问能否确定初态、方向及取舍')
    if card['question_type'] == '实验' and re.search('取下|更换|拆去|重新|断开|改变', prompt):
        readings = [str(p['part_id']) for p in card['parts']
                    if re.search('示数|读数|读出', ''.join(map(block_text, p['blocks'])))]
        if readings:
            flag(readings, '操作前后读数条件可能不同，核对各问使用的状态')
    if card['options']:
        conclusion = re.search(r'故选[择：:\s]*([A-E、，,\s]+)[。．.]?\s*$', solution)
        if conclusion:
            from answer_sections import choice_key

            answer = choice_key(''.join(map(block_text, card['answer'])))
            key = choice_key(conclusion[1])
            if answer and key and answer != key:
                flag(sorted(set(key) ^ set(answer)), '解析末尾的选项和答案不符，核实判分依据', 'focus')
        # An ordinal in one option does not necessarily constrain the others.
        if re.search('返回|往返|多次|再次', stem) and not re.search('首次|第.次', stem):
            ordinary = [o['label'] for o in card['options']
                        if not re.search('首次|第.次', ''.join(map(block_text, o['blocks'])))]
            if 0 < len(ordinary) < len(card['options']):
                flag(ordinary, '各选项对次数的限定不同，核对多次经过时能否唯一判断', 'focus')
    if ('动摩擦因数' in stem and not re.search('滑动|滑行|相对运动|相对速度|滑过', prompt)):
        flag(['common'], '题给动摩擦因数，核对接触面是否确有相对滑动')
    clues = [w for w in ('忽略', '不计', '始终', '持续', '首次', '第一次', '假设', '默认', '视为')
             if w in solution and w not in prompt]
    if clues:
        flag(['common'], '核对解析中“' + '、'.join(clues[:3]) + '”的题设或推导依据')
    if missing_figure_reference(card):
        flag(['common'], '核实题图或等效文字条件', 'focus')
    if card.get('solution_source') == 'ai_verified' or card.get('adapted') is True:
        flag(['common'], '补写解析或改编后，核实条件能否唯一支持答案')
    return hints


def _problem(code, unit, reason, *, bucket=2):
    return dict(bucket=bucket, code=code, unit=unit, reason=reason)


def review_context(db, ids):
    """Share the vocabulary and stage map for this batch only."""
    stored = _stored(db, ids)
    if not stored:
        return stored, None
    from teaching_scope import Curriculum
    return stored, Curriculum(db)


def _assess(db, card, key, context, allowed, plan, *, hints=False):
    stored, curriculum = context
    prior = stored.get(card['id'])
    if (not has_prompt(card['stem'], card['parts'], card['options'])
            or not has_content(card['answer']) or not has_content(card['solution'])
            or (card.get('solution_review') or {}).get('state') == 'conflict'):
        return _problem('QUESTION_QA_REQUIRED', 'common', '题面、答案或解析缺失、含占位内容或存在冲突')
    if not prior:
        snapshot = dict(state='unreviewed', material_hash=key, hints=_hints(db, card) if hints else [])
        return dict(bucket=0, unit=None, reason='未单独审定，沿用既有门禁', snapshot=snapshot)
    record = _unpack(card['id'], prior)
    if record['material_hash'] != key:
        return _problem('QUESTION_MATERIAL_CHANGED', 'common', '原审定对应的题面、答案、解析或素材已变，请重新复核')
    _validate(record, card, curriculum.names, curriculum.terms)
    checks = record['checks']
    for verdict, code, label in [('wrong', 'QUESTION_QA_FAILED', '已确认有误'),
                                  ('disputed', 'QUESTION_QA_REQUIRED', '仍有争议')]:
        for unit, check in checks.items():
            for aspect, title in ASPECTS.items():
                if check[aspect] == verdict:
                    return _problem(code, unit, title + label + '，须修订或换题', bucket=1 if verdict == 'wrong' else 2)

    # Add per-unit requirements. Existing whole-question scope and teaching gates
    # have independent vetoes. These records never promote a term to primary.
    limits = plan['limits'] if plan else {}
    blocked = set(plan['blocked']) if plan else set()
    if plan:
        allowed = set(plan['allowed_topics']) if allowed is None else set(allowed) & set(plan['allowed_topics'])
    verified = {}
    if limits:
        for term, units in _links(db, card['id']):
            topic, status = curriculum.knowledge(term, allowed, limits, blocked)
            if status == 'evidence':
                for unit in units:
                    verified.setdefault(unit, set()).add(term)
    required = set()
    uncertain = None
    for unit, check in checks.items():
        topics = set(check['required_topics'])
        # A whole-card label cannot prove an independent subquestion's stage.
        evidence = set(verified.get(unit, ()))
        needs_projectile = False
        if unit == 'common':
            evidence.update(verified.get('whole', ()))
        for term in check['required_terms']:
            topic, status = curriculum.knowledge(term, allowed, limits, blocked)
            if status == 'blocked':
                return _problem('OUT_OF_SCOPE', unit, f'必需知识 {term} 已排除或超出当前进度', bucket=1)
            if topic:
                topics.add(topic)
            if status == 'evidence':
                evidence.add(term)
            if status == 'shared':
                needs_projectile = True
            if status == 'review':
                uncertain = _problem('SCOPE_UNVERIFIED', unit, f'{term} 缺少核定的细分进度依据')
        if allowed is not None and (extra := topics.difference(allowed)):
            return _problem('OUT_OF_SCOPE', unit, '本项还需要未授板块 ' + '、'.join(sorted(extra)), bucket=1)
        if needs_projectile and evidence.isdisjoint(curriculum.projectile_terms):
            uncertain = _problem('SCOPE_UNVERIFIED', unit, '射程缺少对应抛体阶段的核定依据')
        proven = {curriculum.position[term][0] for term in evidence}
        if not uncertain and (missing := topics.intersection(limits) - proven):
            uncertain = _problem('SCOPE_UNVERIFIED', unit, '缺少细分进度依据：' + '、'.join(sorted(missing)))
        required.update(topics)
    if uncertain:
        return uncertain
    snapshot = dict(state='checked', review_hash=prior[0], material_hash=key, required_topics=sorted(required))
    return dict(bucket=0, unit=None, reason='同版材料已审定', snapshot=snapshot)


def check_questions(db, items, *, allowed_topics=None, teaching_plan=None):
    """Check the requested IDs or lock items, in addition to ordinary eligibility rules."""
    items = {item if isinstance(item, str) else item['question_id']: item for item in items}
    context = review_context(db, items)
    stored, _ = context
    results = {}
    for ident, item in items.items():
        try:
            card, key = _material(db, ident)
            if not isinstance(item, str):
                locked = material_hash(ident, item['card_render_digest'], item['asset_digests'])
                if locked != key:
                    results[ident] = _problem('QUESTION_MATERIAL_CHANGED', 'common', '草稿与当前题卡材料不同，请重新出稿')
                    continue
                previous = (item.get('scope_snapshot') or {}).get('question_qa') or {}
                if previous.get('review_hash') and ident not in stored:
                    results[ident] = _problem('QUESTION_QA_REQUIRED', 'common', '锁定的审定记录已缺失，请复核')
                    continue
            results[ident] = _assess(db, card, key, context, allowed_topics, teaching_plan)
        except (KeyError, ValueError, TypeError, OSError) as exc:
            results[ident] = _problem('QUESTION_QA_REQUIRED', 'common', f'当前材料或核查记录不可验证：{exc}')
    return results


def require_pass(item, result):
    if result['bucket']:
        unit = result['unit']
        position = item['position']
        raise PackError(result['code'], f'第 {position} 题 [{unit}] {result["reason"]}',
                        position=position, question_id=item['question_id'], unit=unit, reason=result['reason'])


def freeze_review(db, item, card, plan, context):
    ident, scope = item['question_id'], item['scope_snapshot']
    key = material_hash(ident, item['card_render_digest'], item['asset_digests'])
    try:
        result = _assess(db, card, key, context, scope['allowed_topics'], plan, hints=True)
    except (KeyError, ValueError, TypeError, OSError) as exc:
        result = _problem('QUESTION_QA_REQUIRED', 'common', str(exc))
    require_pass(item, result)
    snapshot = scope['question_qa'] = result['snapshot']
    scope['required_topics'] = sorted(set(scope['required_topics']).union(snapshot.get('required_topics', ())))


def pack_summary(lock):
    """Report only the frozen findings. Reprints never access the current database."""
    checked, hints = 0, []
    for item in lock['ordered_items']:
        snapshot = (item.get('scope_snapshot') or {}).get('question_qa') or {}
        checked += snapshot.get('state') == 'checked'
        for hint in snapshot.get('hints', ()):
            hints.append(dict(position=item['position'], question_id=item['question_id'], **hint))
    hints.sort(key=lambda h: h.get('priority') != 'focus')
    return dict(checked=checked, unreviewed=len(lock['ordered_items']) - checked, hints=hints)


def main(argv=None):
    parser = argparse.ArgumentParser(description='按题卡版本核查共用条件、逐问答案解析和所需知识')
    commands = parser.add_subparsers(dest='command', required=True)
    export = commands.add_parser('export')
    export.add_argument('--ids', nargs='+', required=True)
    export.add_argument('--out', type=Path, required=True)
    check = commands.add_parser('check')
    check.add_argument('--file', type=Path, required=True)
    check.add_argument('--apply', action='store_true', help='写入已完整复核的记录，默认仅校验')
    backup = commands.add_parser('backup', help='单独备份全库已登记的审题记录')
    backup.add_argument('--out', type=Path, required=True)
    restore = commands.add_parser('restore', help='从审题备份或 SQLite 恢复点核对、补回审题记录')
    restore.add_argument('--file', type=Path, required=True)
    restore.add_argument('--apply', action='store_true', help='无冲突才补入缺失记录，默认仅预检')
    args = parser.parse_args(argv)
    write = args.command in ('check', 'restore') and args.apply
    try:
        with closing(connect(readonly=not write)) as db, db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            if args.command in ('backup', 'restore'):
                from question_qa_backup import backup_reviews, restore_reviews

                result = (backup_reviews(db, args.out) if args.command == 'backup'
                          else restore_reviews(db, args.file, apply=write))
            elif args.command == 'export':
                if len(set(args.ids)) != len(args.ids):
                    raise ValueError('导出题号重复')
                rows = [review_template(db, ident) for ident in args.ids]
                locations = dict(db.execute("SELECT id,card_relpath FROM questions WHERE id IN (SELECT value FROM json_each(?))",
                                             (canonical_json(args.ids),)))
                with args.out.open('x', encoding='utf-8') as stream:
                    for row in rows:
                        stream.write(canonical_json(row) + '\n')
                result = dict(count=len(rows), out=str(args.out), cards=locations)
            else:
                rows = [json.loads(line, object_pairs_hook=_unique) for line in
                        args.file.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
                changes = apply_reviews(db, rows) if write else len(_prepare(db, rows))
                result = dict(count=len(rows), changes=changes, applied=write)
        print(canonical_json(result))
        return 2 if result.get('conflicts') else 0
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        print(canonical_json(dict(code='QUESTION_QA_INVALID', message=str(exc))))
        return 1


if __name__ == '__main__':
    sys.exit(main())

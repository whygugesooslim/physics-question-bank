"""Translate teaching language into a training goal and an independent knowledge limit.

Only the requested vocabulary and in-memory SQL parameters are used. No progress
is recorded. Query and pack checks share the same ordered three-way decision.
"""
from collections import defaultdict
from dataclasses import dataclass
import json
import re

from build_concepts import normalize
from init_db import ROOT, config
from profile_rules import get_active_rubric_version


@dataclass(frozen=True)
class Mention:
    word: str
    topic: str | None
    step: int | None
    ids: tuple = ()
    broad_alias: bool = False


class Curriculum:
    def __init__(self, conn):
        data = json.loads((ROOT / 'config/teaching_stages.json').read_text(encoding='utf-8'))
        self.stages = {t['topic']: t['stages'] for t in data['topics']}
        taxonomy = config()['topics']
        self.names = {t['code']: t['name'] for t in taxonomy}
        self.chapters = {normalize(s): t['code'] for t in taxonomy
                         for s in (t['code'], t['name'], *t.get('aliases', ()))}
        self.chapters.update({'运动学': 'P1', '电场': 'P9'})
        self.steps, self.position = {}, {}
        for topic, stages in self.stages.items():
            for n, stage in enumerate(stages, 1):
                for word in (stage['name'], *stage.get('aliases', ())):
                    self.steps[normalize(word)] = topic, n
                for ident in stage['terms']:
                    self.position[ident] = topic, n
        self.projectile_terms = {term for stage in self.stages['P4']
                                 if {'M.horizontal_projectile', 'M.oblique_projectile'}.intersection(stage['terms'])
                                 for term in stage['terms']}
        self.terms, self.lookup = {}, {}
        self.trusted = set()
        self.present = bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE name='concepts'").fetchone())
        if self.present:
            for ident, name, dimension, topic, aliases in conn.execute(
                    'SELECT id,name,dimension,coalesce(curriculum_topic,topic_code),aliases_json FROM concepts'):
                self.terms[ident] = name, dimension, topic
                self.trusted.update((normalize(ident), normalize(name)))
                for label in (ident, name, *json.loads(aliases)):
                    self.lookup[normalize(label)] = ident
                if topic in self.stages and len(self.stages[topic]) == 1 and dimension == 'concept':
                    self.position.setdefault(ident, (topic, 1))
        for label, ident in data['aliases'].items():
            self.lookup[normalize(label)] = ident
            self.trusted.add(normalize(label))
        for ident, (_, dimension, topic) in self.terms.items():
            if dimension == 'concept' and ident in self.position and self.position[ident][0] != topic:
                raise ValueError(f'教学阶段与随章板块不符：{ident}')

    def constraints(self, *scopes):
        """Read only teacher inputs. A second scope can tighten, never replace, the first."""
        limits, blocked = {}, set()
        for scope in scopes:
            if not isinstance(scope, dict) or scope.keys() - {'stage_limits', 'exclude_terms'}:
                raise ValueError('teaching_scope 只接受 stage_limits 和 exclude_terms')
            caps, terms = scope.get('stage_limits', {}), scope.get('exclude_terms', [])
            if not isinstance(caps, dict) or not isinstance(terms, list) or not (caps or terms):
                raise ValueError('teaching_scope 需提供章内上限对象 stage_limits 或排除词列表 exclude_terms')
            for topic, value in caps.items():
                if topic not in self.stages:
                    raise ValueError(f'未知教学板块：{topic}')
                stages = self.stages[topic]
                step = next((n for n, s in enumerate(stages, 1) if s['name'] == value), value)
                if type(step) is not int or not 1 <= step <= len(stages):
                    raise ValueError(f'{topic} 教学阶段须为本章阶段全名或 1–{len(stages)} 的整数')
                limits[topic] = min(limits.get(topic, step), step)
            for term in terms:
                if not isinstance(term, str) or term not in self.terms:
                    raise ValueError(f'exclude_terms 需使用受控词 ID，无法识别 {term!r}')
                blocked.add(term)
        return limits, blocked

    def knowledge(self, ident, allowed, limits, blocked):
        """Classify a term once for both SQL filtering and per-unit requirements."""
        _, dimension, subject = self.terms[ident]
        position = self.position.get(ident)
        # Only concepts and explicitly located models imply a chapter.
        topic = position[0] if position else subject if dimension == 'concept' else None
        if ident in blocked or (topic and allowed is not None and topic not in allowed):
            return topic, 'blocked'
        if topic not in limits:
            return topic, None
        if position:
            return topic, 'evidence' if position[1] <= limits[topic] else 'blocked'
        # A shared formula can accompany a verified projectile model, never prove one.
        if ident == 'P4.projectile_range':
            first = self.position.get('M.horizontal_projectile')
            if first and limits[topic] >= first[1]:
                return topic, 'shared'
        return topic, 'review'

    def name(self, ident):
        return self.terms[ident][0] if ident in self.terms else ident

    def chapter(self, topic):
        name = self.names[topic]
        if normalize(name) in self.lookup:
            return next((s for s, t in self.chapters.items() if t == topic and s not in self.lookup
                         and not s.isascii()), name)
        return name

    def mention(self, word):
        ident = self.lookup.get(word)
        pos = self.steps.get(word)
        if ident:
            # A target's ordinary practice limit can be later than its first use.
            ordinary = self.steps.get(normalize(self.name(ident)))
            topic, step = pos or ordinary or self.position.get(ident, (None, None))
            if not topic and ident in self.terms and self.terms[ident][1] == 'concept':
                topic = self.terms[ident][2]
            return Mention(word, topic, step, (ident,), not pos and word not in self.trusted)
        if pos:
            topic, step = pos
            # A stage can spell out a particular goal or several parallel goals.
            # Generic chapter descriptions (e.g. “基础”) cover earlier stages too.
            inner = [i for label, i in self.lookup.items() if label in word and label in self.trusted
                     and self.position.get(i, (None,))[0] == topic]
            if not inner and self.names[topic] not in word:
                inner = self.stages[topic][step-1]['terms']
            return Mention(word, topic, step, tuple(dict.fromkeys(inner)))
        return Mention(word, self.chapters[word], None)

    def scan(self, text):
        words = self.lookup.keys() | self.steps.keys() | self.chapters.keys()
        # Prefer explicit names to overlapping fragments of a loose alias.
        hits = []
        for word in words:
            if len(word) == 1 and word != text:
                continue
            start = text.find(word)
            while start >= 0:
                end = start + len(word)
                if not (re.fullmatch(r'p\d+', word) and text[end:end+1].isdigit()):
                    hits.append((start, end, word))
                start = text.find(word, end)
        accepted = []
        for a, b, word in sorted(hits, key=lambda h: (h[0]-h[1], h[2] not in self.trusted, h[0])):
            if not any(a < y and b > x for x, y, _ in accepted):
                accepted.append((a, b, self.mention(word)))
        return sorted(accepted)


_UNTAUGHT = r'(?:(?:还|暂时|尚|暂)?(?:没(?:有)?|未)(?:学|讲|教|授|上)(?:过|到|完)?)'
_NEG = (r'(?:不要|不用|(?<![分特区识判鉴])别|不出|不含|不考|不练|不碰|不涉及|不包括|不能|不允许|禁止|排除|跳过|避开|去掉)'
        r'(?:有|用到?|使用|出现|出|学|考|练|带上?|涉及|包含|的|[:：])*')
_THROUGH = r'(?:学到|讲到|教到|上到|授至|截至|截止到?|只到|仅到|到|进度(?:为|是)?|上限(?:为|是)?)(?:了|[:：])?'
_LEARNED = r'(?:学过|学了|已学|已授|教过|讲过|学完|已经学过)'
_ONLY = r'(?:(?:只|仅)(?:' + _LEARNED + r'|学|允许|用|教|讲)|限于|范围(?:是|为)?|已授板块)'
_SUPPORT = r'(?:允许|可(?:以)?|能)(?:涉及到?|(?:使|借)?用到?|带上?|含有|包含|有|作为?先备)?'
_LIST = r'(?:[、,和与及或]|以及)+'
_RANGE = re.compile(r'p(\d+)[–—~至-]p?(\d+)')
_START = r'(?:刚(?:刚)?(?:学到?|入门|开始)|入门|初学|初步)'


def _parse(c, text, *, through=False):
    def expand(match):
        lo, hi = map(int, match.groups())
        if not 1 <= lo <= hi <= len(c.stages):
            raise ValueError('教学章节区间无效')
        return '、'.join('p' + str(i) for i in range(lo, hi+1))

    text = normalize(text)
    if interval := _RANGE.fullmatch(text):
        # One explicit set, not a sequence of independent upper bounds.
        return [('allowed', c.mention(code)) for code in expand(interval).split('、')]
    text = _RANGE.sub(expand, text)
    text = re.sub('有界(?!磁场)', '有界磁场', text)
    hits = c.scan(text)
    results = []
    for index, (a, b, m) in enumerate(hits):
        left = text[hits[index-1][1] if index else 0:a]
        right = text[b:hits[index+1][0] if index+1 < len(hits) else None]
        # “平抛还没学圆周” negates the next term, “平抛，圆周还没学” the preceding one.
        last = index + 1 == len(hits)
        tail = right if last or re.search('[,。;]', right) else ''
        mode = None
        for kind, pattern in (('unlearned', _UNTAUGHT), ('exclude', _NEG), ('learned', _LEARNED),
                              ('support', _SUPPORT + r'|作为?先备|作为?辅助')):
            if re.match(r'(?:都|也|先|暂时|尚|已经)*(?:' + pattern + r')(?:了|过|的题)?(?:$|[,。;])', tail):
                mode = kind
                # A trailing qualifier can govern a list, but never another clause.
                start = index
                while start and re.fullmatch(r'[、和与及或]', text[hits[start-1][1]:hits[start][0]]):
                    start -= 1
                    if results[start][0] == 'target':
                        results[start] = mode, results[start][1]
                break
        if re.search(_UNTAUGHT + '$', left):
            mode = 'unlearned'
        elif re.search(_NEG + '$', left):
            mode = 'exclude'
        elif re.match('(?:之|以)?前', right):
            mode = 'before'
        elif re.search(_ONLY + '[:：]?$', left):
            mode = 'allowed'
        elif re.search(_SUPPORT + '[:：]?$', left):
            # “可以用到” grants permission, not a progress endpoint (“到”).
            mode = 'support'
        elif re.search(_THROUGH + '$', left) or re.match('为止|及以前|及之前', right):
            mode = 'through'
        elif re.search(_LEARNED + '[:：]?$', left):
            mode = 'learned'
        elif not mode and results and re.fullmatch(_LIST, left) and not re.match('专题|为主|主练', right):
            mode = results[-1][0]
        if re.search(_START + '[,。]?(?:出点|练习|练)?$', left) or re.match('[,。]?' + _START, right):
            if len(m.ids) == 1 and m.ids[0] in c.position:
                m = Mention(m.word + '入门', *c.position[m.ids[0]], m.ids)
        results.append((mode or ('through' if through else 'target'), m))
    return results


def _context_goal(text, context, allowed):
    """Resolve a broad subject or a reference such as 这章 only against known progress."""
    match = re.search('电磁学|电学|力学|这一?章|本章|当前章|基础概念', text)
    if not match:
        return None
    label = match.group()
    topics = {m.topic for m in context if m.topic} or set(allowed or ())
    if label in ('电学', '电磁学', '力学'):
        groups = json.loads((ROOT / 'config/paper_structure.json').read_text(encoding='utf-8'))['module_groups']
        topics &= set(groups['mechanics' if label == '力学' else 'electromagnetism'])
    return Mention(label, next(iter(topics)) if len(topics) == 1 else None, None)


def resolve_teaching(conn, teaching=None, taught_through=None, *, allowed_topics=None, not_taught=(),
                     teaching_scope=None):
    """Return a JSON-safe plan. None means no teaching filter, [] means no allowed chapters."""
    if teaching is None and taught_through is None and teaching_scope is None:
        return None
    c = Curriculum(conn)
    chapters = list(c.stages)
    caps, exclusions = c.constraints(teaching_scope) if teaching_scope is not None else ({}, set())
    issues, notices, notes = [], [], []
    text = normalize(teaching or '')
    requests = _parse(c, text) if text else []
    ceilings = _parse(c, taught_through, through=True) if taught_through else []
    # A method can introduce a progress statement, but has no chapter of its own.
    if any(m.topic for mode, m in ceilings if mode in ('through', 'learned', 'allowed')):
        ceilings = [(mode, m) for mode, m in ceilings if mode != 'through' or m.topic or
                    not all(i in c.terms and c.terms[i][1] == 'method' for i in m.ids)]
    if taught_through is not None and not any(mode != 'support' for mode, _ in ceilings):
        issues.append('未识别教学进度，请明确 --taught-through 的终点')
    for raw, parsed in ((text, requests), (normalize(taught_through or ''), ceilings)):
        if re.search(_NEG + '|' + _UNTAUGHT, raw) and not any(
                mode in ('unlearned', 'exclude') for mode, _ in parsed):
            issues.append('有排除条件未识别，请明确要排除的板块或受控词')
    grouped = defaultdict(list)
    for mode, m in requests + ceilings:
        grouped[mode].append(m)
    goals = grouped['target']
    if teaching is not None and not goals:
        context = [Mention(c.chapter(t), t, n) for t, n in caps.items()]
        broad = _context_goal(text, grouped['through'] + grouped['allowed'] + grouped['learned'] + context,
                              allowed_topics)
        if broad and broad.topic:
            goals.append(broad)
            notes.append('按已知进度定位本章')
        elif broad:
            issues.append('无法确定所指章节，请指定板块或 --taught-through')
        elif not requests and not ((caps or ceilings or allowed_topics is not None) and re.fullmatch(
                r'(?:只|仅)?(?:复习|回顾|巩固)(?:已学|已授|学过)(?:内容|知识|部分)?', text)):
            issues.append('未识别训练目标，请使用明确的板块、考点、模型或方法')
        elif any(mode == 'support' for mode, _ in requests) and not any(
                mode in ('through', 'before', 'allowed', 'learned') for mode, _ in requests):
            issues.append('只识别出可借用的知识，请明确主练目标')
        elif re.search(r'主练|主考|专题', text):
            issues.append('未确定主练目标，请与允许涉及的知识分开指定')
    quota = bool(re.search(r'少量|为主.+(?:少|辅|搭配)|各(?:出|要)?\d+|占\d+%', text))
    if quota:
        issues.append('有不同题量要求，请按目标和进度分组指定题数')
    # A broad context and its subordinate topic do not form two alternative goals.
    specific = {m.topic for m in goals if m.ids}
    goals = [m for m in goals if m.ids or m.topic not in specific]
    targets = list(dict.fromkeys(i for m in goals for i in m.ids))
    target_topics = list(dict.fromkeys(m.topic for m in goals if not m.ids and m.topic))
    if any(m.broad_alias for m in goals):
        notes.append('该别名对应较宽的受控词，具体考法仍需核验')
    if len(targets) + len(target_topics) > 1:
        notes.append('任一目标为主项即可，逐项保证题数请分组')
    if any(i not in c.terms for i in targets):
        issues.append('当前词表缺少目标关联，需复核')

    limits, blocked, skipped = {}, exclusions.copy(), set(not_taught or ())
    supplied = set(chapters if allowed_topics is None else allowed_topics)
    unknown = (supplied | skipped) - set(chapters)
    if unknown:
        raise ValueError('未知教学板块：' + '、'.join(sorted(unknown)))
    inferred = False
    basis = '档案或显式板块范围' if allowed_topics is not None else ''
    listed, learned, support = grouped['allowed'], grouped['learned'], grouped['support']
    # Only a stated set is exhaustive. “也可以用” never turns a supporting topic into a goal.
    if learned and all(not m.ids and not m.step for m in learned):
        listed = listed + learned
    if listed:
        for field in (requests, ceilings):
            explicit = {m.topic for mode, m in field if mode in ('allowed', 'learned') and m in listed}
            if explicit:
                supplied &= explicit
        basis = '明确列出的已授板块'
    # A chapter cap never adds a topic to a profile or an explicit set. Without
    # either, it supplies the cumulative horizon instead of a training target.
    if caps and not basis:
        inferred = True
        supplied &= set(chapters[:1+max(chapters.index(t) for t in caps)])
        basis = '按指定阶段推断累计范围'
    ends = grouped['through'] + grouped['before']
    if ends:
        topics = [m.topic for m in ends if m.topic]
        if any(not m.topic or (m.ids and not m.step) for m in ends):
            issues.append('无法据该词确定进度，请指定明确的章节或阶段')
        if topics:
            # Separate explicit upper bounds intersect. Parallel targets never set such a bound.
            last = min(chapters.index(t) for t in topics)
            supplied &= set(chapters[:last+1])
            basis = (basis + '与' if basis else '') + '明确进度上限'
    elif not basis:
        horizon = [m.topic for m in goals + learned + support if m.topic]
        if not horizon:
            horizon = [m.topic for m in grouped['unlearned'] if m.topic]
        if horizon:
            inferred = True
            supplied = set(chapters[:1+max(chapters.index(t) for t in horizon)])
            basis = '按教学顺序推断累计范围'
        else:
            basis = '没有进度依据，不由方法或模型推断章节'

    def cap(topic, step):
        if step < 1:
            skipped.add(topic)
        elif step < len(c.stages[topic]):
            limits[topic] = min(limits.get(topic, step), step)

    def cover(members):
        # Several learned points describe one stage of progress, not competing ceilings.
        furthest = {}
        for m in members:
            if m.step:
                furthest[m.topic] = max(furthest.get(m.topic, 0), m.step)
        for topic, step in furthest.items():
            cap(topic, step)

    cover(listed + learned)
    cover([m for m in goals if re.search(_START + '|基础', m.word)])
    if inferred and not caps:
        cover(goals + support + learned)
    for topic, step in caps.items():
        cap(topic, step)
    for m in grouped['through']:
        if m.step:
            cap(m.topic, m.step)
    for m in grouped['before'] + grouped['unlearned'] + grouped['exclude']:
        blocked.update(m.ids)
        if m.topic and not m.step and not m.ids:
            skipped.add(m.topic)
        elif m.step and m not in grouped['exclude']:
            first = min((c.position[i][1] for i in m.ids if i in c.position), default=m.step)
            cap(m.topic, first-1)
    allowed = [t for t in chapters if t in supplied and t not in skipped]
    limits = {t: limits[t] for t in allowed if t in limits}
    for topic in caps:
        if topic not in allowed:
            notices.append(f'{c.chapter(topic)}不在已授范围内，章内上限不增加已授板块')

    def beyond(ident):
        topic, n = c.position.get(ident, (None, None))
        return ident in blocked or (topic in limits and n > limits[topic])

    for m in goals + grouped['through'] + support:
        feedback = issues if m in goals else notices
        if m.topic and m.topic not in allowed:
            feedback.append(f'{m.word}不在已授范围内，保留原有范围限制')
        elif m.ids and all(map(beyond, m.ids)):
            feedback.append(f'{m.word}与未授内容或进度上限冲突')
    if not allowed:
        issues.append('没有可用的已授板块')
    if not c.present:
        issues.append('缺少受控词表，不能核实主项和教学进度')
    concept_only = bool(target_topics and re.search('基础概念|概念题', text))
    labels = [c.name(i) for i in targets]
    for t in target_topics:
        labels.append(c.chapter(t) + ('基础概念' if concept_only else '' if t in limits else '（整章）'))
    summary = ['主练' + '、'.join(labels) if labels else '按进度复习，不限单一主项', basis]
    if issues and not labels:
        summary[0] = '训练目标或进度待确认'
    if quota:
        summary[0] = '多组训练，需分组指定主目标和题数'
    optional = [m.word for m in support if (not m.topic or m.topic in allowed) and not any(map(beyond, m.ids))]
    if optional:
        summary.append('可借用' + '、'.join(optional))
    progress = {m.topic: m.step for m in grouped['through'] if m.topic in allowed}
    progress.update({t: n for t, n in caps.items() if t in allowed})
    progress.update(limits)
    if progress:
        summary.append('、'.join(c.chapter(t) + ('学到' + c.stages[t][n-1]['name'] if n else '（整章）')
                                 for t, n in progress.items()))
    elif allowed_topics is not None:
        summary.append('未指定章内细分进度')
    denied = grouped['exclude'] + grouped['unlearned']
    if denied or exclusions:
        summary.append('排除' + '、'.join([m.word for m in denied] + [c.name(i) for i in sorted(exclusions)]))
    plan = dict(allowed_topics=allowed, targets=targets, target_topics=target_topics, limits=limits,
                blocked=sorted(blocked), conflicts=list(dict.fromkeys(issues + notices)), unresolved=bool(issues),
                concept_only=concept_only, inferred=inferred, summary='；'.join(summary + notes))
    if len(goals) == 1 and goals[0].broad_alias:
        plan['alias_hint'] = goals[0].word
    return plan


def _rules(conn, params, scope_sql, plan):
    """One CASE for ranking, diagnostics and selected-ID checks, with indexed lookups."""
    def bind(value):
        params.append(value)
        return '?' + str(len(params))

    def among(ids):
        # Keep SQLite on this question's short list of links instead of probing
        # (question_id, concept_id) for every entry in the set of excluded terms.
        return 'CAST(tc.concept_id AS TEXT) IN (SELECT value FROM json_each(' + bind(json.dumps(sorted(ids))) + '))'

    def linked(condition):
        return ('EXISTS (SELECT 1 FROM question_concepts tc WHERE tc.question_id=q.id AND '
                + condition + ')')

    yield f'({scope_sql})=1', 1, '题目板块、必需章节或所用考点超出已授范围'
    if plan.get('unresolved', bool(plan['conflicts'])):
        yield '1', 2, '。'.join(plan['conflicts'])
        return
    c = Curriculum(conn)
    limits = plan['limits']
    targets = set(plan['targets'])
    allowed = set(plan['allowed_topics'])
    blocked = set(plan['blocked'])
    skill_signals, uncertain = set(), set()
    evidence, shared = defaultdict(set), set()
    for ident, (_, dimension, _) in c.terms.items():
        topic, status = c.knowledge(ident, allowed, limits, plan['blocked'])
        if status == 'blocked':
            if topic and topic not in allowed:
                skill_signals.add(ident)  # The base scope SQL already rejects these links.
            else:
                blocked.add(ident)
        elif status == 'evidence':
            evidence[topic].add(ident)
        elif status == 'shared':
            shared.add(ident)
        elif status == 'review':
            uncertain.add(ident)
        if (dimension == 'concept' or not plan.get('concept_only')) and topic in plan['target_topics']:
            targets.add(ident)
    if blocked:
        yield linked(among(blocked)), 1, '主项、副项或先备涉及排除内容或超出细分进度'
    yield ("cs.scope_status IS NOT 'complete' OR json_array_length(cs.required_topics_json)=0",
           2, '必需章节未核全或缺失')
    primary = "tc.role='primary' AND tc.confidence<>'rule'"
    yield 'NOT ' + linked(primary), 2, '没有核定的主项关联'
    if uncertain:
        skill_signals.update(uncertain)
        yield linked(among(uncertain)), 2, '所需考点缺少当前细分进度依据，需复核'
    if shared:
        verified = linked("tc.confidence<>'rule' AND " + among(c.projectile_terms & evidence['P4']))
        yield f'{linked(among(shared))} AND NOT {verified}', 2, '射程缺少对应抛体阶段的核定依据'
    for topic in limits:
        ids = evidence[topic]
        t = bind(topic)
        required = f'(q.topic_code={t} OR {t} IN (SELECT value FROM json_each(cs.required_topics_json)))'
        verified = linked("tc.confidence<>'rule' AND " + among(ids))
        yield f'{required} AND NOT {verified}', 2, f'{topic} 缺少核定的细分进度依据'
    if targets or plan['target_topics']:
        yield 'NOT ' + linked(primary + ' AND ' + among(targets)), 1, '核定的主项不匹配训练目标'

    # Skills are weak, negative-only evidence. Check them only for otherwise
    # eligible candidates, never as a source of primary goals or admission.
    skill_signals.update(i for i in blocked if i in c.terms and c.terms[i][1] != 'method')
    names = {s for s, i in c.lookup.items() if i in skill_signals}
    for topic, stages in c.stages.items():
        taught = limits.get(topic, len(stages)) if topic in plan['allowed_topics'] else 0
        for stage in stages[taught:]:
            # Exact skill names only: do not expand a cross-chapter method's aliases.
            names.update(stage.get('review_skills', ()))
    columns = {r[1] for r in conn.execute('PRAGMA table_info(question_profiles)')}
    if names and {'question_id', 'part_id', 'rubric_version', 'skill_tags_json'} <= columns:
        test = f"""EXISTS (SELECT 1 FROM question_profiles whole, json_each(whole.skill_tags_json) skill
                   WHERE whole.question_id=q.id AND whole.part_id=''
                   AND whole.rubric_version={bind(get_active_rubric_version(conn))}
                   AND lower(trim(skill.value)) IN (SELECT value FROM json_each({bind(json.dumps(sorted(names)))})))"""
        yield test, 2, '整题画像技能与进度或排除条件冲突，需核对实际解法'


def teaching_bucket(conn, params, scope_sql, plan):
    """Extend query_bank.scope_bucket: 0 eligible, 1 excluded, 2 needs review."""
    if plan is None:
        return scope_sql
    cases = (f'WHEN {test} THEN {code}' for test, code, _ in _rules(conn, params, scope_sql, plan))
    return 'CASE ' + ' '.join(cases) + ' ELSE 0 END'


def explain_questions(conn, plan, question_ids):
    """Return {id: {bucket, reason}} using precisely the query decision for those IDs."""
    from query_bank import scope_bucket

    if not question_ids:
        return {}
    present = bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE name='concepts'").fetchone())
    params = [json.dumps(list(question_ids))]
    scope = scope_bucket(params, plan['allowed_topics'], present)
    rules = list(_rules(conn, params, scope, plan))
    tests = ' '.join(f'WHEN {test} THEN {index}' for index, (test, *_) in enumerate(rules))
    join = 'LEFT JOIN question_concept_scopes cs ON cs.question_id=q.id' if present else ''
    result = {}
    for ident, index in conn.execute(f'''
            SELECT q.id, CASE {tests} ELSE -1 END FROM json_each(?1) j
            CROSS JOIN questions q ON q.id=j.value {join}''', params):
        _, bucket, reason = rules[index] if index >= 0 else ('', 0, '主项和整题进度均符合')
        result[ident] = dict(bucket=bucket, reason=reason)
    return result

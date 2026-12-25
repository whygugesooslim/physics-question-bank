"""Backfill high-confidence year and region from pool 04 paper titles."""
import argparse
import json
import re
import unicodedata
from collections import Counter
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from card_store import atomic_json
from init_db import DB, connect


SEPARATOR = r'\s*[-‐–—~至]\s*'
ACADEMIC_RANGE = re.compile(rf'(?<!\d)(\d{{4}}|\d{{2}}){SEPARATOR}(\d{{4}}|\d{{2}})(?!\d)')
CALENDAR_YEAR = re.compile(r'(?<!\d)((?:19|20)\d{2})\s*年(?!度|份)')
UPPER = re.compile(r'第一学期|上学期|高[一二三]\s*\(上\)')
LOWER = re.compile(r'第二学期|下学期|高[一二三]\s*\(下\)')
PROVINCES = (
    '北京 天津 河北 山西 内蒙古 辽宁 吉林 黑龙江 上海 江苏 浙江 安徽 福建 江西 山东 河南 '
    '湖北 湖南 广东 广西 海南 重庆 四川 贵州 云南 西藏 陕西 甘肃 青海 宁夏 新疆 香港 澳门 台湾'
).split()
PROVINCE_LABELS = re.compile(
    '(' + '|'.join(PROVINCES) + r')(?:省|自治区|特别行政区)'
)
GD_CITIES = (
    '广州 深圳 珠海 汕头 佛山 韶关 河源 梅州 惠州 汕尾 东莞 中山 江门 阳江 茂名 '
    '湛江 肇庆 清远 潮州 揭阳 云浮'
).split()
GD_CITY = re.compile('|'.join(city + ('市' if city == '中山' else '') for city in GD_CITIES))
CROSS_REGION = re.compile(r'(?:多省|跨省|数省|[两三四五六七八九十2-9]省|多地区|京津冀|黑吉辽|江浙沪)[^()]{0,14}联考')
COURSE_LABELS = {'I': '课标Ⅰ', 'II': '课标Ⅱ', 'III': '课标Ⅲ'}
COMPILED = re.compile(r'分类汇编|真题汇编|试题汇编|历年真题|真题重组|广东专用')
SOURCE_KEY = 'question_id=? AND pool=? AND source_file=? AND source_position=?'


def paper_title(source_file):
    path = unicodedata.normalize('NFKC', source_file).replace('\\', '/')
    return Path(path.rsplit('/', 1)[-1].rsplit(' ! ', 1)[-1]).stem


def extract_year(title):
    ranges = list(ACADEMIC_RANGE.finditer(title))
    years = set(CALENDAR_YEAR.findall(title))
    if not ranges:
        return int(years.pop()) if len(years) == 1 else None
    if len(ranges) != 1 or years:
        return None
    match = ranges[0]
    first, last = match.groups()
    if len(first) != len(last):
        return None
    suffix = title[match.end():].lstrip()
    if len(first) == 4 and not suffix.startswith('学年'):
        return None
    start, end = int(first), int(last)
    if len(first) == 2:
        start += 2000
        end += 2000
    upper, lower = bool(UPPER.search(title)), bool(LOWER.search(title))
    if end != start + 1 or not 1900 <= start < 2100 or upper == lower:
        return None
    if lower or re.search(r'(?<!\d)0?1\s*月', title):
        return end
    return start


def extract_region(title):
    if CROSS_REGION.search(title):
        return None
    named = set(PROVINCE_LABELS.findall(title))
    # A full province/city label is stronger evidence than an institution's name.
    named.update(city for city in ('北京', '天津', '上海', '重庆') if city + '市' in title)
    provinces = named or {province for province in PROVINCES if province in title}
    national = set(re.findall(r'全国([甲乙])卷', title))
    course = set(re.findall(r'\(\s*(?:新)?课标\s*(III|II|I)\s*(?:卷)?\s*\)', title))
    if not (national or course) and '全国卷' in title:
        return None
    regions = provinces | {'全国' + mark for mark in national} | {COURSE_LABELS[mark] for mark in course}
    if regions:
        return regions.pop() if len(regions) == 1 else None
    if '全国统一高考' in title:
        return None
    return '广东' if GD_CITY.search(title) else None


@lru_cache(maxsize=4096)
def extract_metadata(source_file):
    normalized = unicodedata.normalize('NFKC', source_file)
    if 'manifest.json#' in normalized.casefold():
        return None, None
    title = paper_title(normalized)
    if COMPILED.search(title):
        return None, None
    return extract_year(title), extract_region(title)


def plan(db):
    changes = []
    samples = {}
    pools = {}
    for row in db.execute('''
        SELECT question_id, pool, source_file, source_position, year, region
        FROM question_sources WHERE year IS NULL OR region IS NULL
        ORDER BY pool, source_file, question_id, source_position
    '''):
        ident, pool, source_file, position, year, region = row
        counts = pools.setdefault(pool, Counter(eligible=0, updated=0, year=0, region=0))
        counts['eligible'] += 1
        guess_year, guess_region = extract_metadata(source_file) if pool == '04' else (None, None)
        fill_year = year is None and guess_year is not None
        fill_region = region is None and guess_region is not None
        if fill_year or fill_region:
            counts['updated'] += 1
            counts['year'] += fill_year
            counts['region'] += fill_region
            changes.append(dict(key=[ident, pool, source_file, position], before=[year, region],
                                after=[guess_year if fill_year else year, guess_region if fill_region else region]))
        bucket = (pool, fill_year, fill_region)
        examples = samples.setdefault(bucket, {})
        if len(examples) < 3:
            examples.setdefault(source_file, dict(pool=pool, source_file=source_file,
                                                year=guess_year if fill_year else None,
                                                region=guess_region if fill_region else None))
    for (pool,) in db.execute('SELECT DISTINCT pool FROM question_sources'):
        pools.setdefault(pool, Counter(eligible=0, updated=0, year=0, region=0))
    return changes, dict(pools=dict(sorted(pools.items())),
                         samples=[sample for examples in samples.values() for sample in examples.values()])


def apply(db):
    db.execute('BEGIN IMMEDIATE')
    changes, report = plan(db)
    snapshot = None
    if changes:
        snapshot = DB.with_name(f'backfill_sources-{uuid4().hex}.json')
        atomic_json(snapshot, dict(version=1, database=str(DB.resolve()), changes=changes))
        db.executemany(f'''
            UPDATE question_sources SET year=coalesce(year, ?), region=coalesce(region, ?)
            WHERE {SOURCE_KEY}
        ''', [(*change['after'], *change['key']) for change in changes])
    return dict(report, snapshot=str(snapshot) if snapshot else None)


def rollback(db, snapshot):
    payload = json.loads(snapshot.read_text(encoding='utf-8'))
    if payload.get('version') != 1 or payload.get('database') != str(DB.resolve()):
        raise ValueError('快照版本或目标数据库不匹配')
    db.execute('BEGIN IMMEDIATE')
    restored = 0
    for change in payload['changes']:
        key, before, after = change['key'], change['before'], change['after']
        row = db.execute(f'SELECT year, region FROM question_sources WHERE {SOURCE_KEY}', key).fetchone()
        current = list(row) if row is not None else None
        if current == before:
            continue
        if current != after:
            raise ValueError(f'出处已变更或删除，回滚未写入：{key}')
        db.execute(f'UPDATE question_sources SET year=?, region=? WHERE {SOURCE_KEY}', (*before, *key))
        restored += 1
    return dict(restored=restored, snapshot=str(snapshot))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true', help='预览各池回填统计及样本')
    mode.add_argument('--apply', action='store_true', help='先保存回滚快照，再写入主库')
    mode.add_argument('--rollback', type=Path, metavar='SNAPSHOT', help='用指定快照精确恢复')
    args = parser.parse_args()
    if not DB.is_file():
        parser.error(f'主库不存在：{DB}')
    try:
        with closing(connect(readonly=args.dry_run)) as db, db:
            if args.dry_run:
                db.execute('BEGIN')
                _, report = plan(db)
            elif args.apply:
                report = apply(db)
            else:
                report = rollback(db, args.rollback)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

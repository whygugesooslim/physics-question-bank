"""按年份和原题号列出广东高考物理整题。"""
import argparse
from contextlib import closing
import json

from init_db import ROOT, connect, json_line
from profile_rules import get_active_rubric_version
from query_bank import check_selected_questions, resolve_query_spec

INDEX_PATH = ROOT/'config/gd_originals.json'
if not INDEX_PATH.exists():
    INDEX_PATH = ROOT/'config/gd_originals.example.json'
INDEX = json.loads(INDEX_PATH.read_text(encoding='utf-8'))
PAPERS = {int(year): paper for year, paper in INDEX['papers'].items()}


def paper_sources(db, year):
    """Require the year, region, file and printed number to belong to the same source row."""
    originals = {}
    for ident, number in db.execute("""
            SELECT DISTINCT question_id, source_question_no FROM question_sources
            WHERE year=? AND region='广东' AND pool='04' AND source_file=?""",
            (year, PAPERS[year]['source_file'])):
        if not number.isdecimal() or not 1 <= int(number) <= len(INDEX['points']):
            raise ValueError(f'{year} 年原卷题号异常：{number}')
        number = int(number)
        if number in originals or ident in originals.values():
            raise ValueError(f'{year} 年原卷第 {number} 题的题号或题卡重复，请核对出处')
        originals[number] = ident
    return originals


def lookup(db, years=None):
    spec = resolve_query_spec({}, conn=db, rubric_version=get_active_rubric_version(db))
    items, missing, editions = [], [], {}
    for year in sorted(set(years or PAPERS)):
        paper = PAPERS[year]
        editions[str(year)] = paper['edition']
        originals = paper_sources(db, year)
        checked = check_selected_questions(db, spec, list(originals.values()))
        eligible = {row['id']: row['question_type'] for row in checked['items']}
        for number, points in enumerate(INDEX['points'], 1):
            ident = originals.get(number)
            if ident not in eligible:
                missing.append(dict(year=year, number=number, reason='未通过选题检查' if ident else '原卷出处缺失'))
                continue
            items.append(dict(year=year, number=number, points=points, id=ident, question_type=eligible[ident],
                              pool='04', source_file=paper['source_file']))
    return dict(total=len(items), items=items, missing=missing, editions=editions, points_note=INDEX['points_note'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--year', type=int, action='append', choices=sorted(PAPERS), help='可重复，默认列出全部年份')
    parser.add_argument('--json', action='store_true', help='以 JSON 输出题号、分值和出处')
    args = parser.parse_args()
    with closing(connect(readonly=True)) as db:
        db.execute('BEGIN')
        try:
            result = lookup(db, args.year)
        except ValueError as exc:
            parser.error(str(exc))
    if args.json:
        print(json_line(result))
        return
    print(result['points_note'])
    for year, edition in result['editions'].items():
        print(f"\n{year} 年广东物理 · {edition} · {PAPERS[int(year)]['source_file']}")
        for row in result['items']:
            if row['year'] == int(year):
                score = f"{row['points']} 分" if row['points'] is not None else '待核'
                print(f"{row['number']:>2}  {row['question_type']}  {score}  {row['id']}")
    for row in result['missing']:
        print(f"{row['year']} 年第 {row['number']} 题未列出，{row['reason']}")


if __name__ == '__main__':
    main()

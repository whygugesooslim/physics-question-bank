"""用内置高考真题演示按进度选题、合并检索结果，以及可选的双版导出。"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from init_db import SAMPLE_ROOT, connect
from profile_rules import get_active_rubric_version
from query_bank import resolve_query_spec, select_candidates

SEARCHES = ('嫦娥六号绕月飞行，求卫星的轨道周期和速度', '卫星绕行星做圆周运动，比较轨道半径、速度与周期')


def select(db):
    year, count = db.execute('SELECT max(year),count(DISTINCT question_id) FROM question_sources').fetchone()
    version = get_active_rubric_version(db)

    def search(**filters):
        spec = resolve_query_spec(dict(year=year, topic='P5', level='L2-L3', **filters),
                                  conn=db, rubric_version=version)
        return select_candidates(db, spec)

    print(f'内置 {year} 年高考物理真题，共 {count} 题。')
    before = search()
    after = search(up_to='P5')
    print(f"按年份、板块和难度筛选，{year} 年 P5 万有引力与宇宙航行 L2–L3 共 {before['total']} 题。")
    print(f"只学到 P5 时，排除 {after['scope_summary']['out_of_scope']} 道还需后续章节的题，"
          f"可选 {after['total']} 题。")
    # 每次检索都用正式查询的题族过滤。合并两个列表时，优先保留首次命中的题。
    selected = {}
    hits = 0
    for description in SEARCHES:
        result = search(up_to='P5', semantic=description, limit=3)
        items = result['items'][:result['semantic_matches']]
        print(f'\n检索“{description}”')
        for item in items:
            source = item['matched_sources'][0]
            label = f"{source['region']} · {source['source_question_no']}"
            stem = ' '.join(item['stem_text'].split())
            print(f"  {label}  {item['question_type']} {item['overall_level']}  {stem[:50]}"
                  + ('…' if len(stem) > 50 else ''))
            selected.setdefault(item['family_id'], item['id'])
            hits += 1
    print(f'\n两次检索共选出 {hits} 条结果，按题族合并后保留 {len(selected)} 道题。')
    return list(selected.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', type=Path, metavar='目录', help='将选中的题导出为双版 Word 和 PDF')
    args = parser.parse_args()
    with closing(connect(readonly=True, root=SAMPLE_ROOT)) as db:
        db.execute('BEGIN')
        ids = select(db)
    if args.export:
        if not ids:
            parser.error('本年度没有符合条件的题目，请调整示例条件')
        cmd = [sys.executable, str(ROOT / 'tools/build_exam.py'), '--sample', '--ids', *ids,
               '--up-to', 'P5', '--theme', '万有引力与宇宙航行', '--number', '01',
               '--output-dir', str(args.export)]
        result = subprocess.run(cmd, stdout=subprocess.PIPE)
        if result.returncode:
            parser.exit(result.returncode, '导出失败，请检查依赖、LibreOffice 和输出目录。\n')
        report = json.loads(result.stdout)
        print(f"学生版和答案版的 Word、PDF 已导出到 {report['output']}")
        for warning in report['warnings']:
            print(warning)


if __name__ == '__main__':
    main()

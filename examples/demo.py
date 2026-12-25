"""用四道自编题演示进度筛选和同类题去重。仅使用内存数据库。"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from init_db import SCHEMA, config
from profile_rules import V2, level_v2
from query_bank import resolve_query_spec, select_candidates

# 题族、板块、题干、解题要点、答案。前两道题考查同一种解法。
QUESTIONS = [
    ('速度变化', 'P1', '小车沿直线匀加速，4 s 内速度从 2 m/s 增至 10 m/s，求加速度。',
     '用末速度减初速度，再除以时间。', '2 m/s²'),
    ('速度变化', 'P1', '列车沿直线匀加速，5 s 内速度从 8 m/s 增至 23 m/s，求加速度。',
     '将速度的增加量除以所用时间。', '3 m/s²'),
    ('位移', 'P1', '小球从静止开始沿直线匀加速，3 s 后速度为 6 m/s，求这段时间的位移大小。',
     '用初、末速度的平均值乘时间。', '9 m'),
    ('动力学', 'P3', '质量为 2 kg 的滑块受到 8 N 的恒定合力，求加速度大小。',
     '由牛顿第二定律将合力除以质量。', '4 m/s²'),
]


def main():
    topics = {item['code']: item['name'] for item in config()['topics']}
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(SCHEMA)
        for number, (family, topic, stem, move, answer) in enumerate(QUESTIONS, 1):
            ident = f'Q{number:024x}'
            db.execute("""
                INSERT INTO questions(id,family_id,content_hash,topic_code,topic_name,
                    question_type,stem_text,has_images,has_solution,solution_source,card_relpath,status)
                VALUES(?,?,?,?,?,'计算',?,0,1,'official','','ready')
            """, (ident, family, sha256(stem.encode()).hexdigest(), topic, topics[topic], stem))
            db.execute("""
                INSERT INTO question_concept_scopes(question_id,scope_status,required_topics_json)
                VALUES(?,'complete',?)
            """, (ident, json.dumps([topic])))
            scores = (1, 1, 0, 1, 1)
            db.execute("""
                INSERT INTO question_profiles(question_id,rubric_version,info,insight,integration,
                    reasoning_load,math_load,context_role,facts,key_move,after_hint,skill_tags_json,
                    derived_tags_json,overall_level,review_status)
                VALUES(?,?,?,?,?,?,?,'none',?,?,?,'[]','[]',?,'draft')
            """, (ident, V2, *scores, stem, move, f'核对结果为 {answer}。', level_v2(*scores)))

        spec = resolve_query_spec({'allowed_topics': ['P1']}, conn=db, rubric_version=V2)
        eligible = select_candidates(db, spec, choose_family_representative=False)
        selected = select_candidates(db, spec)
        print(f"共 {len(QUESTIONS)} 题，已学直线运动可选 {eligible['total']} 题，同题族去重后 {selected['total']} 题。")
        for n, item in enumerate(selected['items'], 1):
            print(f"{n}. {item['stem_text']}\n   {item['key_move']} {item['after_hint']}")


if __name__ == '__main__':
    main()

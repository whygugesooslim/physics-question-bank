"""Validate and merge one or more profile JSONL files in one transaction."""
import argparse
import json
from pathlib import Path

from init_db import config, connect, json_line
from profile_rules import (PROFILE_COLUMNS as COLUMNS, V1, ProfileError,
                           get_active_rubric_version, require_active_rubric_version, validate_whole_profile)


def validated(row, *, expected_version, derived_rules):
    row = dict(row)
    row.setdefault('part_id', '')
    if not isinstance(row.get('question_id'), str) or not row['question_id'].strip():
        raise ProfileError('PROFILE_INVALID', 'question_id 须为非空文本')
    part = row['part_id']
    if not isinstance(part, str) or (part and expected_version != V1):
        raise ProfileError('PROFILE_INVALID', '本次量规仅接受整题画像')
    tags = row.get('skill_tags')
    if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
        raise ProfileError('PROFILE_INVALID', 'skill_tags 须为非空标签组成的列表，可为空列表')
    row.update(skill_tags_json=json_line(sorted(set(tags))), derived_tags_json='[]')
    # Retain the existing V1 subquestion input format and its legacy grade.
    validate_whole_profile(dict(row, part_id=''), expected_version=expected_version)
    execution = max(row['reasoning_load'], row['math_load'])
    measures = dict(row, execution=execution)
    derived = [
        rule['tag'] for rule in derived_rules
        if all(measures[key] >= low for key, low in rule.get('min', {}).items())
        and all(measures[key] <= high for key, high in rule.get('max', {}).items())
    ]
    if 'execution' in row and row['execution'] != execution:
        raise ProfileError('PROFILE_INVALID', 'execution 与负荷不符')
    if 'derived_tags' in row and row['derived_tags'] != derived:
        raise ProfileError('PROFILE_INVALID', '派生标签与规则不符')
    row['derived_tags_json'] = json_line(derived)
    return tuple(row[k] for k in COLUMNS)


def load_profiles(paths, *, expected_version, derived_rules):
    rows = {}
    for path in sorted(paths):
        for line_no, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = validated(json.loads(line), expected_version=expected_version, derived_rules=derived_rules)
                key = row[:3]
                if key in rows and rows[key] != row:
                    raise ValueError('同一画像在输入分片中出现冲突')
                rows[key] = row
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f'{path}:{line_no}: {exc}') from None
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('shards', nargs='+', type=Path)
    args = ap.parse_args()
    keys = ','.join(COLUMNS)
    marks = ','.join('?' for _ in COLUMNS)
    updates = ','.join(f'{key}=excluded.{key}' for key in COLUMNS[3:])
    try:
        with connect() as db:
            version = get_active_rubric_version(db)
            rows = load_profiles(args.shards, expected_version=version,
                                 derived_rules=config()['rubric']['derived_rules'])
            db.execute('BEGIN IMMEDIATE')
            require_active_rubric_version(db, version)
            db.executemany(f'INSERT INTO question_profiles({keys}) VALUES ({marks}) '
                           f'ON CONFLICT(question_id,part_id,rubric_version) DO UPDATE SET {updates}',
                           (rows[key] for key in sorted(rows)))
    except (ValueError, OSError) as exc:
        ap.error(str(exc))
    print(f'已合并 {len(rows)} 条画像')


if __name__ == '__main__':
    main()

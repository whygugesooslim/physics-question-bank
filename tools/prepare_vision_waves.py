"""Resolve the audited scan catalog and export deterministic vision tasks."""
import argparse
import json
import re
from pathlib import Path

from init_db import ROOT, json_line
from answer_sections import choice_key

POOL_ORDER = ('03', '06', '07', '08')
REL_MANIFEST = '02_题库/_直接出卷素材/manifest.json'


def scan_arguments(parser, *, images=True, audit_required=False):
    parser.add_argument('--manifest', required=True, type=Path, help='本批扫描素材清单')
    if images:
        parser.add_argument('--image-root', type=Path, help='本批扫描原图根目录，默认使用清单所在目录')
    parser.add_argument('--audit', required=audit_required, type=Path, help='与本批清单 ID 一致的去重审计 JSON')


def catalog(manifest, audit=None):
    entries = json.loads(manifest.read_text(encoding='utf-8'))['records']
    records = {r['id']: r for r in entries if r.get('status') == '可直接出卷'}
    if len(records) != sum(r.get('status') == '可直接出卷' for r in entries):
        raise ValueError('素材清单 ID 重复')
    if audit is None:
        return records, [dict(id=i, pool=record['pool'], match=None) for i,record in records.items()]
    matches = json.loads(audit.read_text(encoding='utf-8'))['matches']
    if len(matches) != len(records) or {r['id'] for r in matches} != records.keys():
        raise ValueError('素材清单与去重审计的 ID 集合不一致')
    if any(records[r['id']]['pool'] != r['pool'] for r in matches):
        raise ValueError('素材清单与去重审计的题源池不一致')
    return records, matches


def source_record(record, match=None):
    anchor = (match or {}).get('source_anchor') or {}
    manifest = record.get('source_manifest', REL_MANIFEST)
    return dict(pool=record['pool'], source_file=f"{manifest}#{record['id']}",
                source_question_no=str(record['number']), index_position=0,
                year=anchor.get('year'), region=anchor.get('region'), legacy_star=None)


def image_paths(record, side, base):
    base = base.resolve()
    paths = []
    for item in record[f'{side}_images']:
        raw = item['path']
        suffix = raw.split('/_直接出卷素材/', 1)[-1]
        path = (base / suffix).resolve(strict=True)
        if not path.is_relative_to(base) or not path.is_file():
            raise ValueError(f'{record["id"]}: 图件路径无效 {raw}')
        paths.append(str(path))
    if not paths:
        raise ValueError(f'{record["id"]}: 缺少 {side} 原图')
    return paths


def task(record, base):
    return dict(source_asset_id=record['id'], pool=record['pool'], topic=record['topic'],
                topic_name=record.get('topic_name'), type_hint=type_hint(record),
                ocr_text=record.get('text', ''), solution_ocr_text=record.get('solution_text', ''),
                question_images=image_paths(record, 'question', base),
                solution_images=image_paths(record, 'solution', base))


def type_hint(record):
    kind = record.get('qtype')
    if kind != '选择':
        return kind
    first = record.get('solution_text', '').lstrip()
    found = re.match(r'(?:\d+[.．、]\s*)?(?:【答案】\s*|答案[:：]\s*)?([A-D](?:\s*[、,，]?\s*[A-D]){0,3})(?![A-Za-z0-9])', first)
    key = choice_key(found[1]) if found else None
    return '多选' if key and len(key) > 1 else ('单选' if key else '选择')


def pilot_ids(records, pending):
    ids = []
    for pool in POOL_ORDER:
        candidates = [records[i] for i in sorted(pending) if records[i]['pool'] == pool]
        for kind in ('单选', '多选', '实验', '计算'):
            matching = [r for r in candidates if type_hint(r) == kind]
            if not matching:
                raise ValueError(f'{pool} 无可识别的 {kind} 试点题')
            def priority(r):
                stem = r.get('text', '')
                return (-bool(re.search('如图|见图|下图|图所示', stem)),
                        -bool(re.search(r'[=Δθ√]|\d\s*(?:m/s|Ω|kg|cm)', stem)), r['id'])
            ids.append(min(matching, key=priority)['id'])
    return ids


def write_jsonl(path, tasks):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json_line(t)+'\n' for t in tasks), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    scan_arguments(ap)
    ap.add_argument('--output', required=True, type=Path, help='v2/shards 下尚未创建的新批次目录')
    ap.add_argument('--chunk-size', type=int, help='分波导出待转任务，每波最多此题数')
    ap.add_argument('--pilot', action='store_true', help='先为 03/06/07/08 各挑四种题型，再导出剩余任务')
    args = ap.parse_args()
    if args.chunk_size is not None and args.chunk_size < 1:
        ap.error('chunk-size 须为正数')
    output = args.output.resolve()
    if output == ROOT/'shards' or not output.is_relative_to(ROOT/'shards') or output.exists():
        ap.error('输出须在 v2/shards 下且尚未存在')
    try:
        records, audit = catalog(args.manifest, args.audit)
        pending = {r['id'] for r in audit if not r['match']}
        base = args.image_root or args.manifest.resolve().parent
        resolved = {i: task(records[i], base) for i in sorted(pending)}
        ids = pilot_ids(records, pending) if args.pilot else []
    except (ValueError, OSError, KeyError, TypeError) as exc:
        ap.exit(1, f'{exc}\n')
    ordered = [resolved[i] for i in sorted(pending-set(ids), key=lambda i: (resolved[i]['pool'],i))]
    if args.chunk_size:
        for offset in range(0,len(ordered),args.chunk_size):
            label = f'wave_{1+offset//args.chunk_size:03}'
            write_jsonl(output/label/'tasks.jsonl',ordered[offset:offset+args.chunk_size])
    else:
        write_jsonl(output/'tasks.jsonl', ordered)
    if ids:
        write_jsonl(output/'pilot/tasks.jsonl', [resolved[i] for i in ids])
    print(json_line(dict(resolved=len(resolved),pilot=len(ids),chunk_size=args.chunk_size)))


if __name__ == '__main__':
    main()

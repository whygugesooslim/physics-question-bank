"""Merge completed extraction shards into the main SQLite bank."""
import argparse
import json
from pathlib import Path

from init_db import ROOT, config, json_line
from ready_merge import merge_ready


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('shards',nargs='+',type=Path)
    ap.add_argument('--topics',type=Path,help='复核后待定题 ID 到统一板块码映射')
    ap.add_argument('--ready-only',action='store_true',help=argparse.SUPPRESS)
    ap.add_argument('--preview',action='store_true',help='只读预检严格发布与出处挂接')
    ap.add_argument('--profiles',action='append',default=[],type=Path,help='严格发布的整题画像 JSONL，可重复')
    ap.add_argument('--solutions',action='append',default=[],type=Path,help='严格发布的补解析 JSONL，可重复')
    args=ap.parse_args()
    try:
        paths=sorted({p.resolve(strict=True) for p in args.shards})
    except OSError as exc:
        ap.error(str(exc))
    if any(not p.is_relative_to(ROOT/'shards') for p in paths):
        ap.error('分片必须在 v2/shards 内')
    topics={}
    if args.topics:
        by_code={row['code']:row for row in config()['topics']}
        try:
            topics={ident:by_code[code] for ident,code in json.loads(args.topics.read_text(encoding='utf-8')).items()}
        except (ValueError,KeyError,TypeError) as exc:
            ap.error(f'逐题板块映射有误：{exc}')
    try:
        result=merge_ready(paths,topics,args.profiles,args.solutions,preview=args.preview)
    except (ValueError,KeyError,TypeError,OSError) as exc:
        ap.error(str(exc))
    print(json_line(result))


if __name__=='__main__':
    main()

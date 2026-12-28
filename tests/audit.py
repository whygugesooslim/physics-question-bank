"""Read-only cross-check of live bank, asset paths, and project documentation."""
import argparse
import json
import re
from urllib.parse import unquote, urlsplit

from _test_setup import IGNORE_LOCAL, ROOT
from card_store import card_directory,read_card
from ingest_docx import all_runs, card_blocks, has_figures, xml
from init_db import connect
from profile_rules import get_active_rubric_version, validate_whole_profile

BLOCKED = re.compile(r'(?:(?:\.\./|/Volumes/[^\n"\x27]*?/)(?:物理题库(?!_v2)|题库与工作流_20261127|复制这个)(?=[/"\x27\s]|$)|/Volumes/Transfer(?=[/"\x27\s]|$)|\.parent\s*/\s*["\x27](?:物理题库|题库与工作流_20261127|复制这个)["\x27])')
LINKS = re.compile(r'\]\(([^)]+)\)|(?m:^\[[^\]]+\]:\s*(\S+))')


def paths(node):
    if isinstance(node,dict):
        if 'path' in node:
            yield node['path']
        for value in node.values():
            yield from paths(value)
    elif isinstance(node,list):
        for value in node:
            yield from paths(value)


def check_markdown():
    excluded={'.git','.venv','vendor','交付'}
    docs=sorted(path for entry in ROOT.iterdir() if entry.name not in excluded
                for path in (entry.rglob('*.md') if entry.is_dir()
                             else [entry] if entry.suffix=='.md' else []))
    links=0
    for doc in docs:
        for match in LINKS.finditer(doc.read_text()):
            link=unquote((match[1] or match[2]).strip('<>'))
            parsed=urlsplit(link)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            links+=1
            target=(doc.parent/parsed.path).resolve()
            assert target.is_relative_to(ROOT) and target.exists(),(doc,link)
    return len(docs),links


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-count',type=int)
    expected=parser.parse_args().expected_count
    refs=set()
    images=set()
    occurrences=omml_nodes=0
    with connect(readonly=True) as db:
        assert [r[0] for r in db.execute('PRAGMA integrity_check')]==['ok']
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        rows=db.execute('SELECT * FROM questions ORDER BY id').fetchall()
        active = get_active_rubric_version(db)
        profile_ids=set()
        for p in db.execute("SELECT * FROM question_profiles WHERE part_id=''"):
            validate_whole_profile(p, expected_version=p['rubric_version'], require_rated=False)
            if p['rubric_version'] == active and p['overall_level'] is not None:
                profile_ids.add(p['question_id'])
        assert rows and profile_ids <= {r['id'] for r in rows}
        if expected is not None:
            assert len(rows)==expected, (len(rows), expected)
        card_entries = {path for path in (ROOT/'cards').iterdir()
                        if path.name != '.DS_Store' or not path.is_file() or path.is_symlink()}
        assert {card_directory(r['id']) for r in rows} == card_entries
        for row in rows:
            assert row['status']=='ready'
            card=read_card(row['id'],row['card_relpath'])
            assert card['status']==row['status']
            assert card['question_type']==row['question_type'],row['id']
            assert has_figures(card)==row['has_images'],row['id']
            assert card['answer'] and card['solution'] and card['topic_code']==row['topic_code']
            folder=card_directory(row['id'])
            for run in all_runs(card_blocks(card)):
                if run['kind']=='image':
                    images.add(folder/run['path'])
                elif run['kind']=='omml':
                    omml_nodes+=len(xml(run['xml'].encode()).xpath('descendant-or-self::*[local-name()="oMath"]'))
            for rel in paths(card):
                occurrences+=1
                target=folder/rel
                if target in refs:
                    continue
                assert target.is_relative_to(folder/'assets') and target.resolve(strict=True)==target
                assert target.is_file() and target.stat().st_size>0
                refs.add(target)
    code_files=[*ROOT.glob('tools/*.py'),*(x for x in (ROOT/'config').rglob('*')
                                           if x.is_file() and not IGNORE_LOCAL(x.parent, [x.name]))]
    for path in code_files:
        assert not BLOCKED.search(path.read_text()),path
    docs,links=check_markdown()
    print(json.dumps(dict(cards=len(rows),ready=len(rows),complete_profiles=len(profile_ids),
          unique_assets=len(refs),unique_images=len(images),omml_nodes=omml_nodes,
          asset_references=occurrences,broken_assets=0,old_or_shard_asset_links=0,
          orphans=0,integrity='ok',foreign_key_violations=0,code_and_config_files=len(code_files),
          old_directory_hard_links=0,markdown_files=docs,checked_local_links=links,broken_markdown_links=0),
          ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()

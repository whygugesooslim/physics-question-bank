"""校验两个外挂包的文件边界，通过后一次生成 SHA256SUMS.txt。"""
import argparse
from hashlib import file_digest
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

from init_db import ROOT

NOTICE = '题库权利声明.txt'
EXTRA = {'db/physics_bank.sqlite3', 'db/semantic_index.sqlite3', 'config/gd_originals.json',
         'tests/fixtures/concept_gold.jsonl', 'tests/fixtures/concept_gold_v2.jsonl'}
CARD = re.compile(r'cards/Q[0-9a-f]{24}/(card\.json|assets/[a-f0-9]{64}\.(?:png|jpe?g|tiff?))')


def check(path, required):
    with ZipFile(path) as archive:
        names = set(archive.namelist())
        if len(names) != len(archive.infolist()) or not required <= names:
            raise ValueError(f'{path.name} 有重名文件或缺少 {sorted(required - names)}')
        for name in names - required:
            if not CARD.fullmatch(name):
                raise ValueError(f'{path.name} 含非题库文件 {name}')
        if not archive.read(NOTICE).strip() or archive.testzip() is not None:
            raise ValueError(f'{path.name} 权利声明为空或 CRC 校验失败')
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path, help='两个 ZIP 所在的目录')
    folder = parser.parse_args().folder
    files = [folder / f'physics-bank-0{i}.zip' for i in (1, 2)]
    first = check(files[0], EXTRA | {NOTICE})
    second = check(files[1], {NOTICE})
    if first & second != {NOTICE}:
        raise ValueError('两个包除权利声明外还有重复路径')
    names = first | second
    # Git 不会将已跟踪的文件列为 ignored。还能发现以后误改的忽略规则。
    ignored = subprocess.check_output(['git', 'check-ignore', '--stdin', '-z'], cwd=ROOT,
                                      input=('\0'.join(names) + '\0').encode())
    conflicts = names - set(ignored.decode().split('\0'))
    if conflicts:
        raise ValueError(f'解压会改动 Git 工作区，首个冲突路径为 {min(conflicts)}')
    cards = {name.split('/')[1] for name in names if name.endswith('/card.json')}
    if not cards or any(name.split('/')[1] not in cards for name in names if name.startswith('cards/')):
        raise ValueError('未找到题卡或有素材缺少对应的题卡')
    hashes = []
    for path in files:
        with path.open('rb') as f:
            hashes.append(f"{file_digest(f, 'sha256').hexdigest()}  {path.name}\n")
    (folder / 'SHA256SUMS.txt').write_bytes(''.join(hashes).encode())
    print(f'{len(cards):,} 道题，数据路径与 Git 跟踪文件无重叠，已生成 SHA256SUMS.txt')


if __name__ == '__main__':
    main()

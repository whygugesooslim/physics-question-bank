"""Verify the local Python, font bundle, LibreOffice and a read-only bank lookup."""
import argparse
from contextlib import closing
import importlib
import platform
import sqlite3
import subprocess
import sys
from pathlib import Path

import card_store
from build_semantic_index import fts5_available, index_path
from init_db import FONTS, ROOT, SAMPLE_ROOT, bank_root, connect, main_db_path, office_command, resolve_soffice
from pack_lock import delivery_root
from profile_rules import get_active_rubric_version


def report_paths(db):
    root = bank_root(db, flat_root=card_store.ROOT)
    index = index_path(db)
    print(f'程序根目录 · {ROOT}')
    print(f'Python 解释器 · sys.executable={sys.executable} · sys.base_prefix={sys.base_prefix}')
    label = '示例库' if root == SAMPLE_ROOT else '主库'
    print(f'{label}文件 · {main_db_path(db) or "内存或临时库"}')
    print(f'题卡目录 · {root / "cards" if root else "未定位"}')
    print(f'旁路索引 · {index or "未定位"}')
    delivery = delivery_root(ROOT)
    print(f'交付根目录 · {delivery}')
    print(f'默认出卷目录 · {delivery}/<学生或通用>/<卷种编号_专题_日期>')
    print(f'活动画像版本 · {get_active_rubric_version(db)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--soffice', type=Path, help='LibreOffice 可执行文件路径')
    parser.add_argument('--sample', action='store_true', help='检查内置示例库，默认只检查主库')
    args = parser.parse_args()
    try:
        with closing(connect(readonly=True, root=SAMPLE_ROOT if args.sample else None)) as db:
            report_paths(db)
            row = db.execute("SELECT id FROM questions WHERE status='ready' LIMIT 1").fetchone()
        if row is None:
            raise ValueError('所选题库没有 ready 题')
        for module in ('lxml.etree', 'docx', 'PIL.Image', 'pypdf', 'pdfplumber', 'pypdfium2'):
            importlib.import_module(module)
        for name in ('NotoSerifCJKsc-Regular.otf', 'NotoSerifCJKsc-Bold.otf',
                     'LiberationSerif-Regular.ttf', 'LiberationSerif-Bold.ttf',
                     'LiberationSerif-Italic.ttf', 'LiberationSerif-BoldItalic.ttf',
                     'DejaVuMathTeXGyre.ttf', 'opens___.ttf',
                     'DejaVuSansMono.ttf', 'DejaVuSansMono-Oblique.ttf',
                     'DejaVuSerif.ttf', 'DejaVuSerif-Italic.ttf',
                     'LinLibertine_R_G.ttf', 'LinLibertine_RI_G.ttf'):
            with (FONTS/name).open('rb') as handle:
                if handle.read(4) not in (b'OTTO', b'\0\1\0\0'):
                    raise ValueError(f'字体文件格式不符 {name}')
        path = resolve_soffice(args.soffice)
        version = subprocess.run([office_command(path), '--version'], check=True, capture_output=True,
                                 text=True, errors='replace', timeout=30).stdout.strip()
        print(f'Python {platform.python_version()} {platform.machine()} · 依赖和字体检查通过')
        print(f'{version or "LibreOffice"} · {path}')
        print(f'SQLite 只读查询通过 · {row[0]}')
        if fts5_available():
            print("SQLite FTS5 检查通过 · unicode61 + bm25()")
        else:
            print("SQLite FTS5 不可用 · 语义检索将自动降级为纯 Python bigram BM25")
    except (ImportError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f'环境检查失败 · {exc}\n')


if __name__ == '__main__':
    main()

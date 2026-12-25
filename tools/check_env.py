"""Verify the local Python, font bundle, LibreOffice and a read-only bank lookup."""
import argparse
import importlib
import platform
import subprocess
from pathlib import Path

from build_semantic_index import fts5_available
from init_db import FONTS, connect, office_command, resolve_soffice


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--soffice', type=Path, help='LibreOffice 可执行文件路径')
    args = parser.parse_args()
    try:
        for module in ('lxml.etree', 'docx', 'PIL.Image', 'pypdf', 'pdfplumber', 'pypdfium2', 'openpyxl'):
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
        with connect(readonly=True) as db:
            row = db.execute("SELECT id FROM questions WHERE status='ready' LIMIT 1").fetchone()
        if row is None:
            raise ValueError('主库没有 ready 题')
        print(f'Python {platform.python_version()} {platform.machine()} · 依赖和字体检查通过')
        print(f'{version or "LibreOffice"} · {path}')
        print(f'SQLite 只读查询通过 · {row[0]}')
        if fts5_available():
            print("SQLite FTS5 检查通过 · unicode61 + bm25()")
        else:
            print("SQLite FTS5 不可用 · 语义检索将自动降级为纯 Python bigram BM25")
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'环境检查失败 · {exc}\n')


if __name__ == '__main__':
    main()

"""Check Python, render Chinese text through LibreOffice and read the selected bank."""
import argparse
import importlib
import platform
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
import sqlite3

from build_semantic_index import fts5_available
from init_db import DB, SAMPLE_ROOT, connect, office_command, resolve_soffice
from layout import font


def check_chinese(soffice):
    # A PDF may contain text while the glyphs themselves are invisible.
    from build_exam import configure, export_pdfs
    from docx import Document
    from pdf_io import open_pdf_render, render_page_image, pdf_page_texts

    with TemporaryDirectory(prefix='physics-font-') as work:
        folder = Path(work)
        doc = Document()
        sample = '高中物理万有引力与宇宙航行'
        configure(doc, sample, '测试')
        doc.sections[0].footer.paragraphs[0].clear()
        doc.save(folder/'probe.docx')
        export_pdfs(soffice, folder, folder, ('probe',))
        path = folder/'probe.pdf'
        text = ''.join(''.join(pdf_page_texts(path)).split())
        with open_pdf_render(path) as pdf:
            image = render_page_image(pdf[0], scale=2).convert('L')
        if sample not in text or sum(image.histogram()[:200]) < 100:
            raise ValueError('PDF 中文未正常显示，请按 README 安装中文字体后重试')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--soffice', type=Path, help='LibreOffice 可执行文件路径')
    args = parser.parse_args()
    try:
        for module in ('lxml.etree', 'docx', 'PIL.Image', 'pypdf', 'pdfplumber', 'pypdfium2'):
            importlib.import_module(module)
        path = resolve_soffice(args.soffice)
        version = subprocess.run([office_command(path), '--version'], check=True, capture_output=True,
                                 text=True, errors='replace', timeout=30).stdout.strip()
        check_chinese(path)
        root = None if DB.is_file() else SAMPLE_ROOT
        with closing(connect(readonly=True, root=root)) as db:
            row = db.execute("SELECT id FROM questions WHERE status='ready' LIMIT 1").fetchone()
        if row is None:
            raise ValueError('题库没有 ready 题')
        print(f'Python {platform.python_version()} {platform.machine()} · 依赖和字体检查通过')
        print(f"中文 PDF 试印通过 · 正文 {font('chinese')} · 西文 {font('latin')} · 数学 {font('math')}")
        print(f'{version or "LibreOffice"} · {path}')
        print(f'{"示例库" if root else "完整库"}只读查询通过 · {row[0]}')
        if fts5_available():
            print("SQLite FTS5 检查通过 · unicode61 + bm25()")
        else:
            print("SQLite FTS5 不可用 · 语义检索将自动降级为纯 Python bigram BM25")
    except (ImportError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f'环境检查失败 · {exc}\n')


if __name__ == '__main__':
    main()

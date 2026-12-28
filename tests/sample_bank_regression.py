"""Check the built-in sample, isolation from the main bank, and offline fallback."""
from contextlib import closing, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pdfplumber

from _test_setup import ROOT
from export_sample_bank import verify
from init_db import SAMPLE_ROOT, connect
from pack_lock import PackError, check_delivery_path, read_lock
from pack_adoption import adopt_pack
from check_pack import _swap_template
from build_semantic_index import semantic_scores
from pdf_io import open_pdf_render, render_page_image
from query_bank import parse_args, query


def check_export(folder):
    subprocess.run([sys.executable, ROOT / 'examples/demo.py', '--export', folder],
                   cwd=folder.parent, stdout=subprocess.DEVNULL, check=True)
    audit = json.loads((folder / 'layout_audit.json').read_text(encoding='utf-8'))
    assert not audit['hard_failures']
    lock = read_lock(folder / 'pack_lock.json')
    assert lock['student'] is None and lock['resolved_spec']['sample'] is True
    check = TestCase()
    with patch('sqlite3.connect', side_effect=AssertionError('示例卷不应访问主库')):
        for action, arg in ((adopt_pack, folder), (_swap_template, lock)):
            with check.assertRaises(PackError) as exc:
                action(arg)
            assert exc.exception.details['code'] == 'SAMPLE_READ_ONLY'
    for title in ('学生版', '答案版'):
        stem = audit['editions']['student' if title == '学生版' else 'teacher']
        assert stem.endswith('_' + title)
        assert (folder / f'{stem}.docx').stat().st_size > 0
        path = folder / f'{stem}.pdf'
        # Headless conversion can leave spaces where the CJK glyphs should be.
        with pdfplumber.open(path) as doc:
            chars = [c for c in doc.pages[0].chars if c['text'] in '万有引力与宇宙航行']
        assert chars, f'{title} 缺少中文标题，请检查中文字体'
        with open_pdf_render(path) as pdf:
            page = render_page_image(pdf[0], scale=2).convert('L')
        boxes = ([2 * c[k] for k in ('x0', 'top', 'x1', 'bottom')] for c in chars[:9])
        assert sum(sum(page.crop(box).histogram()[:200]) for box in boxes) > 100, f'{title} 中文未显示'


def main():
    report = verify(SAMPLE_ROOT, 2024)
    assert (report['questions'], report['sources'], report['images']) == (279, 280, 615)
    with closing(connect(readonly=True, root=SAMPLE_ROOT)) as db:
        total, items, scope = query(db, parse_args([
            '--year', '2024', '--topic', 'P5', '--level', 'L2-L3', '--up-to', 'P5',
            '--json', '--with-meta', '--unique-family']))
        assert total == 11 and scope == dict(eligible=11, out_of_scope=5, unverified=0)
        assert len({item['family_id'] for item in items}) == total
        assert query(db, parse_args(['--year', '2025']))[0] == 0
        assert query(db, parse_args(['--concept', '光的偏振']))[0] == 1
        assert db.execute('SELECT count(DISTINCT region) FROM question_sources').fetchone()[0] == 19

    # The CLI and demo must run with only the standard library, even outside the repo.
    with TemporaryDirectory() as tmp:
        def run(*args):
            return subprocess.run([sys.executable, '-S', *args], cwd=tmp,
                                  capture_output=True, check=True, encoding='utf-8')

        check = TestCase()
        with check.assertRaises(ValueError):
            connect(root=SAMPLE_ROOT)
        with check.assertRaises(PackError):
            check_delivery_path(SAMPLE_ROOT / 'draft', None)
        for tool, args in (('query_bank', []), ('build_exam', ['--ids', 'Q' + '0' * 24])):
            denied = subprocess.run([sys.executable, ROOT / 'tools' / f'{tool}.py', '--sample',
                                     '--student', '测试', *args], cwd=tmp, capture_output=True, encoding='utf-8')
            assert denied.returncode == 2 and '--student' in denied.stderr, denied.stderr
        demo = run(ROOT / 'examples/demo.py')
        assert '279 题' in demo.stdout and '保留 5 道题' in demo.stdout
        cli = run(ROOT / 'tools/query_bank.py', '--sample', '--json', '--with-meta',
                  '--semantic', '嫦娥六号绕月飞行，求卫星的轨道周期和速度', '--limit', '3')
        data = json.loads(cli.stdout)
        assert data['total'] == 279 and data['semantic_matches'] > 0
        assert all(item['sources']['pools'] == ['05'] for item in data['items'])
        assert '旁路索引未构建' not in cli.stderr and '旁路索引不可用' not in cli.stderr
        check_export(Path(tmp) / '试卷')

        # Without an index, only the copy of the card beside this database may be read.
        root = Path(tmp).resolve()
        (root / 'db').mkdir()
        shutil.copyfile(SAMPLE_ROOT / 'db/physics_bank.sqlite3', root / 'db/physics_bank.sqlite3')
        with closing(connect(readonly=True, root=root)) as db:
            ident, rel = db.execute("SELECT id,card_relpath FROM questions WHERE question_type='单选' "
                                    "ORDER BY id LIMIT 1").fetchone()
            card = json.loads((SAMPLE_ROOT / rel).read_text(encoding='utf-8'))
            card['options'][0]['blocks'] = [dict(kind='paragraph', runs=[dict(kind='text', value='独立词元')])]
            (root / rel).parent.mkdir(parents=True)
            (root / rel).write_text(json.dumps(card), encoding='utf-8')
            with redirect_stderr(StringIO()) as warning:
                assert set(semantic_scores(db, '独立词元', True)) == {ident}
            assert '旁路索引未构建' in warning.getvalue()
    print('sample bank: storage, CLI, progress filters, isolated semantic fallback and export passed')


if __name__ == '__main__':
    main()

"""Offline checks for document export, private reports and cross-platform file handling."""
from argparse import Namespace
from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lxml import etree

import _test_setup  # Make sibling tools importable.

import build_lesson
import formula_media
import gd_mock
import init_db
import layout
import pack_lock
import paper_structure
import ready_merge
import run_concept_scan
import student_profile
import student_transfer

check = TestCase()


def files(root):
    stage, out = root/'stage', root/'out'
    stage.mkdir()
    (stage/'draft').write_bytes(b'new')
    out.mkdir()
    rename = Path.rename

    def windows_rename(path, target):
        if target.exists():
            raise FileExistsError('target exists')
        return rename(path, target)

    with patch.object(Path, 'rename', windows_rename):
        pack_lock.publish_directory(stage, out)
    stage.mkdir()
    with check.assertRaises(pack_lock.PackError):
        pack_lock.publish_directory(stage, out)
    assert (out/'draft').read_bytes() == b'new'
    report = root/'reports'/'history.json'
    with patch.object(student_transfer.os, 'link', side_effect=OSError('unsupported')):
        for _ in range(2):
            student_transfer._write_report(report, b'original')
        with check.assertRaises(ValueError):
            student_transfer._write_report(report, b'unexpected')
    assert report.read_bytes() == b'original' and list(report.parent.iterdir()) == [report]
    prompt = root/'prompt.txt'
    expected = run_concept_scan.frozen_prompt()
    prompt.write_bytes(expected.replace(b'\n', b'\r\n'))
    with patch.object(run_concept_scan, 'PROMPT', prompt):
        assert run_concept_scan.frozen_prompt() == expected
        prompt.write_bytes(expected + b'!')
        with check.assertRaises(ValueError):
            run_concept_scan.frozen_prompt()


def import_legacy(root):
    # Force an early page spill during migration. The backup must already be complete.
    path = root/'old.sqlite3'
    with closing(sqlite3.connect(path)) as target:
        target.execute('PRAGMA journal_mode=DELETE')
        target.executescript(init_db._BANK_SCHEMA)
    with closing(sqlite3.connect(':memory:')) as source:
        source.row_factory = sqlite3.Row
        source.executescript(init_db.SCHEMA)
        source.execute("INSERT INTO students(student,updated_at) VALUES ('测试生','2025-01-01')")
        payload = student_transfer.export_student(source, '测试生', root=root)
    filename = root/'student.json'
    filename.write_text(json.dumps(payload), encoding='utf-8')

    def connect(*, readonly):
        # Opening and identifying the main bank must precede recovery-point creation.
        conn = init_db.connect(readonly=readonly)
        conn.execute('PRAGMA cache_size=2')
        return conn

    def upgrade(conn):
        assert list((root/'history_backups').glob('*.sqlite3'))
        init_db.ensure_student_schema(conn)

    with (patch.object(init_db, 'DB', path), patch.object(student_profile, 'DB', path),
          patch.object(student_profile, 'ROOT', root), patch.object(student_profile, 'connect', connect),
          patch.object(student_profile, 'ensure_student_schema', upgrade),
          patch.object(student_transfer, 'backup_database', side_effect=AssertionError('backup inside import'))):
        args = Namespace(command='import', file=filename)
        assert student_profile.run_profile_command(args)['status'] == 'imported'
        assert student_profile.run_profile_command(args)['status'] == 'unchanged'
    backup, = (root/'history_backups').glob('*.sqlite3')
    with closing(sqlite3.connect(backup)) as before:
        assert not before.execute("SELECT 1 FROM sqlite_schema WHERE name='student_events'").fetchone()
    with closing(sqlite3.connect(path)) as after:
        assert after.execute('SELECT student FROM students').fetchall() == [('测试生',)]


def media(root):
    prefix = ['C:/Program Files/LibreOffice/soffice.com', '--headless']
    paths = [f'C:/练习 卷/🧲/{i:064d}.wmf' for i in range(800)]
    groups = list(formula_media.conversion_batches(prefix, paths))
    assert len(groups) > 1 and sum(groups, []) == paths
    assert all(len(subprocess.list2cmdline(prefix + g).encode('utf-16-le')) // 2 + 1 <= 30000 for g in groups)
    calls = []

    def mock_draw(cmd, **kwargs):
        assert len(subprocess.list2cmdline(cmd).encode('utf-16-le')) // 2 < 32767
        calls.append(cmd)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, 90)
        target = Path(cmd[cmd.index('--outdir')+1])
        for path in cmd[cmd.index('--outdir')+2:]:
            (target/Path(path).with_suffix('.pdf').name).write_bytes(b'preview')
        return subprocess.CompletedProcess(cmd, 0)

    raw = {f'{i}.emf': str(i).encode() for i in range(450)}
    with (patch.object(formula_media, 'ROOT', root),
          patch.object(formula_media, 'office_command', return_value=prefix[0]),
          patch.object(formula_media, 'office_environment', return_value=nullcontext({})),
          patch.object(formula_media.subprocess, 'run', side_effect=mock_draw),
          patch.object(formula_media, 'rasterize', return_value=b'png'),
          check.assertWarnsRegex(RuntimeWarning, 'TimeoutExpired')):
        result = formula_media.vector_previews(raw)
    assert len(calls) > 1 and 0 < len(result) < len(raw)


def documents(root):
    with patch.object(layout, 'FONTS_PATH', root):
        for os_name, suffix in [('darwin', '_macos'), ('linux', ''), ('win32', '_fallback')]:
            with patch.object(layout.sys, 'platform', os_name):
                assert layout.font('chinese') == layout.layout()['fonts']['chinese' + suffix]
    formula = build_lesson.markup_runs('坐标为 $(x,y)$')[1]
    assert ''.join(etree.fromstring(formula['xml'].encode()).xpath('.//*[local-name()="t"]/text()')) == '(x,y)'
    ids = [f'Q{i:024x}' for i in range(1, 16)]
    spec = dict(single_choice=ids[:7], multiple_choice=ids[7:10], non_choice=[dict(id=i) for i in ids[10:]])
    path = root/'mock.json'
    for value in (True, False, 'false'):
        path.write_text(json.dumps(dict(spec, show_source=value)), encoding='utf-8')
        if type(value) is bool:
            assert gd_mock.load_spec(path)['show_source'] is value
        else:
            with check.assertRaises(ValueError):
                gd_mock.load_spec(path)
    runs = [dict(kind='text', value='实验操作')]
    table = dict(kind='table', rows=[[[runs]]])
    card = dict(question_type='填空', stem=[], parts=[dict(blocks=[table])])
    assert paper_structure.task_form(card) == '实验'
    card['question_type'] = '计算'
    assert paper_structure.task_form(card) == '计算'
    config = paper_structure.structure()['task_form']
    with patch.dict(config, experiment_question_types=['填空', '计算']):
        assert paper_structure.task_form(card) == '实验'

    def choice(value):
        return dict(question_type='单选', answer=[dict(kind='paragraph', runs=[dict(kind='text', value=value)])])
    assert ready_merge.compare_standard(choice('A'), choice('A')) is None
    assert ready_merge.compare_standard(choice('A'), choice('B')) == '同题标准答案冲突'


if __name__ == '__main__':
    with TemporaryDirectory(prefix='physics-portability-') as temporary:
        folder = Path(temporary)
        files(folder)
        import_legacy(folder)
        media(folder)
        documents(folder)
    print('portability: paths, reports, pre-migration backup, CRLF, preview batches, fonts, lessons, mock exams and answers OK')

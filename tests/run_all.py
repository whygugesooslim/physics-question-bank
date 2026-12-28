"""Run the source-only regression suite with the active Python interpreter."""
import os
from pathlib import Path
import subprocess
import sys

TESTS = Path(__file__).resolve().parent
SCRIPTS = (
    'test_omml.py',
    'portability_regression.py',
    'test_mathtype_omml.py',
    'query_bank_regression.py',
    'concept_regression.py',
    'test_annotation_cli.py',
    'semantic_regression.py',
    'question_qa_regression.py',
    'sample_bank_regression.py',
    'vision_merge_regression.py',
    'figure_regression.py',
    'student_profile_regression.py',
    'family_v2_regression.py',
    'history_migration_regression.py',
    'pack_selection_regression.py',
    'pack_adoption_regression.py',
    'teaching_tasks_regression.py',
    'teaching_scope_regression.py',
    'student_events_regression.py',
    'student_transfer_regression.py',
)


def main():
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    for name in SCRIPTS:
        print(f'== {name} ==', flush=True)
        result = subprocess.run([sys.executable, str(TESTS/name)], cwd=TESTS.parent, env=env)
        if result.returncode:
            return result.returncode
    print(f'{len(SCRIPTS)}/{len(SCRIPTS)} passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())

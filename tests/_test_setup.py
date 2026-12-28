"""Load the sibling tools directory when a regression is run as a standalone script."""
from pathlib import Path
from shutil import ignore_patterns
import sys

# A temporary test project must never inherit a deployed delivery destination or local model settings.
IGNORE_LOCAL = ignore_patterns('__pycache__', '*.pyc', '.DS_Store', 'delivery_local.json', 'annotation_local.json')

ROOT = Path(__file__).resolve().parents[1]
TOOLS = str(ROOT / 'tools')
if not sys.path or sys.path[0] != TOOLS:
    sys.path.insert(0, TOOLS)

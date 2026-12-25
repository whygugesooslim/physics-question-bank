"""Load the sibling tools directory when a regression is run as a standalone script."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
TOOLS = str(ROOT / 'tools')
if not sys.path or sys.path[0] != TOOLS:
    sys.path.insert(0, TOOLS)

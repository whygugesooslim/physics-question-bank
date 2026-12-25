"""Keep sibling test imports working under python -m unittest tests.<module>."""
from pathlib import Path
import sys

# Direct script execution already puts tests/ on sys.path.
directory = str(Path(__file__).resolve().parent)
if directory not in sys.path:
    sys.path.insert(0, directory)

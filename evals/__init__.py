import sys
from pathlib import Path

_API_ROOT = str(Path(__file__).resolve().parents[1] / "apps" / "api")
if _API_ROOT not in sys.path:
    sys.path.insert(0, _API_ROOT)

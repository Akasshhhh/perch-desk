"""C6 eval suite. Importing this package puts `backend/` on the path so the suite
uses the real app modules (chat engine, tools, providers) — never a copy."""
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

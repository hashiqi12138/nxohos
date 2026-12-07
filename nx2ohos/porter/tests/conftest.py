"""Ensure nx2ohos/ is on sys.path so `import porter.*` works from any working directory."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

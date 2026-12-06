"""Make the developer scripts importable from every test module.

The tests live in scripts/tests and import the tools that sit one level up; doing it here once keeps
each test file to its own subject.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

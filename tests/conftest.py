import sys
from pathlib import Path

# Make "src" importable as a package from any pytest invocation root; the
# idempotence guard keeps re-inserts harmless when plugins reuse the path.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

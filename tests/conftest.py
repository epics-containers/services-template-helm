"""Make the generated repo's .services/ scripts importable by the tests."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "template" / ".services"))

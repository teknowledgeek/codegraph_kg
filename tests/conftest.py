import sys
from pathlib import Path
import pytest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DEMO = ROOT / "examples" / "billing_demo"


@pytest.fixture()
def graph():
    from codegraph import MemoryStore, ingest
    s = MemoryStore()
    report = ingest(s, DEMO, "billing-demo", "architecture.yaml", requirement_files=["requirements.md"])
    return s, report

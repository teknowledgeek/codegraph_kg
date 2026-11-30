import os as _os
from pathlib import Path as _Path

ENV_FILE = None                          # path of the .env that was loaded (None = none found)
try:
    from dotenv import load_dotenv as _load
    # explicit, deterministic lookup: project root first, then the current directory
    for _cand in (_Path(__file__).resolve().parent.parent / ".env", _Path.cwd() / ".env"):
        if _cand.is_file():
            _load(_cand, override=False)
            ENV_FILE = str(_cand)
            break
except ImportError:
    pass
from .ontology import NODE_TYPES, EDGE_TYPES, OntologyError
from .store import MemoryStore, Ref, make_store
from .queries import GraphService
from .ingest import ingest

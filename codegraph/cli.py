"""Ingest straight from the command line:
   python -m codegraph.cli ingest examples/billing_demo --arch architecture.yaml --req requirements.md --reset
   python -m codegraph.cli stats"""
from __future__ import annotations
import argparse, json
from . import ENV_FILE
from .ingest import ingest
from .store import backend_name, make_store


def main() -> int:
    ap = argparse.ArgumentParser(prog="codegraph")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest")
    i.add_argument("repo"); i.add_argument("--name"); i.add_argument("--arch"); i.add_argument("--req", nargs="*", default=[])
    i.add_argument("--source-roots", nargs="*", default=["src"]); i.add_argument("--reset", action="store_true")
    i.add_argument("--git-history", action="store_true", help="add Commit nodes + timestamped CHANGED_IN edges for every file")
    i.add_argument("--max-commits", type=int, default=1000); i.add_argument("--since", help="only commits after this date")
    sub.add_parser("stats")
    a = ap.parse_args()
    print(f".env: {ENV_FILE or 'NOT FOUND'} | backend: {backend_name()}")
    store = make_store()
    try:
        if a.cmd == "stats":
            print(json.dumps({"backend": type(store).__name__, **store.stats()}, indent=2))
        else:
            r = ingest(store, a.repo, a.name, a.arch, requirement_files=a.req, source_roots=tuple(a.source_roots), reset=a.reset,
                       git_history={"max_commits": a.max_commits, "since": a.since} if a.git_history else None)
            print(json.dumps({k: r[k] for k in ("backend", "code", "history", "stats") if k in r}, indent=2))
            if r["backend"] == "MemoryStore":
                print("WARNING: this used the in-memory store; nothing was written to Neo4j.")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

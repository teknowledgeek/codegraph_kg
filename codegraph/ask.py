"""Ask a question from the command line:
   python -m codegraph.ask "which file handles payment retries"          # uses the configured graph (Neo4j via .env)
   python -m codegraph.ask "..." --demo                                   # in-memory demo graph, no setup
   python -m codegraph.ask "..." --llm                                    # Groq/Anthropic writes the final answer (grounded in retrieved files only)
   python -m codegraph.ask "..." --json                                   # full structured response incl. trace"""
from __future__ import annotations
import argparse, json
from pathlib import Path
from .rag import RagService


def main() -> int:
    ap = argparse.ArgumentParser(prog="ask")
    ap.add_argument("question"); ap.add_argument("--demo", action="store_true"); ap.add_argument("--llm", action="store_true")
    ap.add_argument("--json", action="store_true"); ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--hops", type=int, default=1); ap.add_argument("--no-tests", action="store_true")
    a = ap.parse_args()
    from .store import MemoryStore, make_store
    if a.demo:
        from .ingest import ingest
        store = MemoryStore()
        demo = Path(__file__).resolve().parent.parent / "examples" / "billing_demo"
        ingest(store, demo, "billing-demo", "architecture.yaml", requirement_files=["requirements.md"])
    else:
        store = make_store()
    llm = None
    if a.llm:
        from .llm import make_llm
        llm = make_llm()
    res = RagService(store).query(a.question, top_files=a.top, hops=a.hops, include_tests=not a.no_tests, llm=llm)
    if a.json:
        print(json.dumps(res, indent=2, default=str))
        return 0
    print(f"\n{res['answer']}\n")
    for i, f in enumerate(res["files"], 1):
        print(f"{i}. {f['path']}   score={f['score']}  role={f['role']}" + (f"  last change {f['last_commit_at'][:10]} by {f['last_author']}" if f.get("last_commit_at") else ""))
        for r in f["reasons"]:
            print(f"     - {r}")
        if f["symbols"]:
            print(f"     symbols: {', '.join(f['symbols'])}")
    print("\ntraversal seeds:", ", ".join(f"{s['type']}:{s['id']}({s['strength']})" for s in res["trace"]["seeds"][:6]) or "(none)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

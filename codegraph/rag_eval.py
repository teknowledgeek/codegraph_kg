"""Measure retrieval quality:
   python -m codegraph.rag_eval                      # builds the demo graph in memory and scores examples/rag_eval.yaml
   python -m codegraph.rag_eval --store --cases my.yaml   # score YOUR graph (Neo4j via .env) with your own labeled questions
Reports Hit@1, Hit@3, MRR for positive cases and correct 'nothing applicable' answers for negative cases; exit 1 below thresholds."""
from __future__ import annotations
import argparse, sys, tempfile
from pathlib import Path
import yaml
from .rag import RagService

DEFAULT_CASES = Path(__file__).resolve().parent.parent / "examples" / "rag_eval.yaml"


def evaluate(rag: RagService, cases: list[dict], has_history: bool, **qkw) -> dict:
    rows, pos, neg = [], [], []
    for c in cases:
        if c.get("needs_history") and not has_history:
            rows.append({"q": c["q"], "status": "SKIP", "note": "needs git history"})
            continue
        res = rag.query(c["q"], **qkw)
        got = [f["path"] for f in res["files"]]
        if c.get("expect_none"):
            ok = not got and all(r in {x["id"] for x in res["context"]["requirements"] if not x["has_implementation"]}
                                 for r in c.get("expect_unimplemented", []))
            neg.append(ok)
            rows.append({"q": c["q"], "status": "PASS" if ok else "FAIL", "expected": "(nothing applicable)", "got": got[:3], "answer": res["answer"]})
        else:
            rank = next((i + 1 for i, p in enumerate(got) if p in c["expect"]), None)
            pos.append(rank)
            rows.append({"q": c["q"], "status": "PASS" if rank == 1 else "FAIL" if rank is None else "WARN", "rank": rank,
                         "expected": c["expect"], "got": got[:3],
                         "top_reason": res["files"][0]["reasons"][0] if res["files"] else None})
    n = len(pos)
    return {"rows": rows, "positives": n, "negatives": len(neg),
            "hit@1": sum(1 for r in pos if r == 1) / n if n else None,
            "hit@3": sum(1 for r in pos if r and r <= 3) / n if n else None,
            "mrr": sum(1 / r for r in pos if r) / n if n else None,
            "negatives_correct": sum(neg) / len(neg) if neg else None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default=str(DEFAULT_CASES)); ap.add_argument("--store", action="store_true", help="use the configured graph (no demo ingest)")
    ap.add_argument("--min-hit1", type=float, default=0.8); ap.add_argument("--min-hit3", type=float, default=1.0)
    ap.add_argument("--no-history", action="store_true"); ap.add_argument("--hops", type=int, default=1)
    a = ap.parse_args()
    cases = yaml.safe_load(Path(a.cases).read_text())["cases"]
    from .store import make_store
    if a.store:
        store = make_store()
        has_hist = bool(store.nodes("Commit"))
    else:
        from .store import MemoryStore
        from .ingest import ingest
        store = MemoryStore()
        demo = Path(__file__).resolve().parent.parent / "examples" / "billing_demo"
        repo, git = demo, None
        if not a.no_history:
            try:
                from .demo_history import build_demo_repo
                repo, git = build_demo_repo(Path(tempfile.mkdtemp()) / "demo"), {}
            except Exception as e:
                print(f"(no git history: {e})")
        ingest(store, repo, "billing-demo", "architecture.yaml", requirement_files=["requirements.md"], git_history=git)
        has_hist = git is not None
    r = evaluate(RagService(store), cases, has_hist, hops=a.hops)
    for row in r["rows"]:
        print(f"[{row['status']}] {row['q']}")
        if row["status"] == "SKIP":
            print(f"       {row['note']}")
        elif row["status"] != "PASS":
            print(f"       expected {row['expected']}  got {row['got']}  rank={row.get('rank')}")
            if row.get("answer"):
                print(f"       answer: {row['answer']}")
        elif row.get("top_reason"):
            print(f"       -> {row['got'][0]}   via {row['top_reason']}")
    f = lambda v: "n/a" if v is None else f"{v:.2f}"
    print(f"\npositives={r['positives']}  Hit@1={f(r['hit@1'])}  Hit@3={f(r['hit@3'])}  MRR={f(r['mrr'])}  | negatives={r['negatives']} correct={f(r['negatives_correct'])}")
    bad = (r["hit@1"] is not None and r["hit@1"] < a.min_hit1) or (r["hit@3"] is not None and r["hit@3"] < a.min_hit3) \
        or (r["negatives_correct"] is not None and r["negatives_correct"] < 1.0)
    print("RESULT:", "FAIL (below thresholds)" if bad else "OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

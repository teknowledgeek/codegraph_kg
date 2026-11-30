"""End-to-end check of a RUNNING server:  python -m codegraph.smoke [base_url] [--reset] [--llm] [--history]
Ingests examples/billing_demo through the API, then asserts the headline results of every feature.
Uses only the standard library. Never wipes your graph unless you pass --reset."""
from __future__ import annotations
import json, os, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path

DEMO = Path(__file__).resolve().parent.parent / "examples" / "billing_demo"
FN = "billing.payments.processor.PaymentProcessor.chargeWithRetry"


def call(base, method, path, body=None):
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"X-API-Key": os.environ["API_KEY"]} if os.getenv("API_KEY") else {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    base = (args[0] if args else "http://127.0.0.1:8000").rstrip("/")
    results: list[tuple[bool, str]] = []

    def check(name, cond, detail=""):
        results.append((bool(cond), name))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -> {detail}" if detail and not cond else ""))

    try:
        s, h = call(base, "GET", "/health")
    except Exception as e:
        print(f"[FAIL] cannot reach {base}: {e}\n       Is the server running?  uvicorn codegraph.api:app")
        return 1
    check("server is up", s == 200 and h == {"status": "ok"}, h)
    s, d = call(base, "GET", "/health/deps")
    check("graph database reachable", s == 200 and d.get("store", {}).get("status") == "ok", d)
    print(f"       backend: {d.get('store', {}).get('backend')}  {d.get('store', {}).get('uri', '')}")
    if "--llm" in sys.argv:
        s, d = call(base, "GET", "/health/deps?llm=true")
        check("LLM (Groq/Anthropic) reachable", d.get("llm", {}).get("status") == "ok", d.get("llm"))

    s, r = call(base, "POST", "/ingest", {"repo_path": str(DEMO), "repo_name": "billing-demo", "architecture_file": "architecture.yaml",
                                          "requirement_files": ["requirements.md"], "reset": "--reset" in sys.argv})
    if s == 403:
        print("[SKIP] /ingest is disabled (ALLOWED_ROOTS not set); using data already in the graph.\n"
              f"       To enable: set ALLOWED_ROOTS={DEMO.parent} and restart the server")
    else:
        check("ingest demo repo", s == 200 and r.get("code", {}).get("functions", 0) >= 5, (s, r))
        if s == 200:
            print(f"       wrote to: {r.get('backend')}  | nodes by label: {r.get('stats', {}).get('nodes')}")

    s, t = call(base, "GET", "/traceability/REQ-104")
    check("traceability: REQ-104 -> ADR-008, 2 criteria, code, tests",
          s == 200 and [a["id"] for a in t["adrs"]] == ["ADR-008"] and len(t["acceptance_criteria"]) == 2
          and any(i["fqn"] == FN for i in t["implementations"]) and t["tests"], (s, t))
    s, i = call(base, "GET", "/impact/function?" + urllib.parse.urlencode({"fqn": FN}))
    check("impact: changing chargeWithRetry puts REQ-104 and REQ-110 at risk",
          s == 200 and {x["id"] for x in i["requirements"]} == {"REQ-104", "REQ-110"} and i["tests_to_run"], (s, i))
    s, d = call(base, "GET", "/audit/drift")
    check("drift: checkout -> payment-processor flagged",
          s == 200 and ("comp:checkout", "comp:payment-processor") in [(v["from_component"], v["to_component"]) for v in d["violations"]], (s, d))
    s, o = call(base, "GET", "/audit/orphans")
    check("orphans: REQ-120 unimplemented, legacy_helper undocumented",
          s == 200 and "REQ-120" in [x["id"] for x in o["requirements_without_implementation"]]
          and "billing.utils.legacy_helper" in [u["fqn"] for u in o["undocumented_code"]], (s, o))
    s, c = call(base, "POST", "/graphrag/context", {"requirement_id": "REQ-104", "hops": 2})
    check("graphrag: prompt has ADR constraint + code, no unrelated code",
          s == 200 and "ADR-008" in c["prompt"] and any("def chargeWithRetry" in x["code"] for x in c["snippets"])
          and all(x["fqn"] != "billing.utils.legacy_helper" for x in c["snippets"]), (s, c if s != 200 else ""))
    s, q = call(base, "POST", "/rag/query", {"query": "which file integrates with Stripe"})
    check("rag: 'which file integrates with Stripe' -> gateway.py first, with evidence",
          s == 200 and q["files"] and q["files"][0]["path"] == "src/billing/payments/gateway.py" and q["files"][0]["reasons"], (s, q))
    s, q = call(base, "POST", "/rag/query", {"query": "prevent duplicate charges when a payment is retried"})
    check("rag: duplicate-charge question -> processor.py (+ its test)",
          s == 200 and q["files"][0]["path"] == "src/billing/payments/processor.py"
          and "tests/test_processor.py" in [f["path"] for f in q["files"]], (s, q))
    s, q = call(base, "POST", "/rag/query", {"query": "refund support"})
    check("rag: unimplemented requirement -> no file, REQ-120 flagged",
          s == 200 and q["files"] == [] and "REQ-120" in q["answer"], (s, q))
    s, e = call(base, "PUT", "/nodes/Requirement", {"id": "X"})
    check("ontology rejects invalid writes (422)", s == 422, (s, e))

    if "--history" in sys.argv:
        from .demo_history import build_demo_repo
        hist_repo = build_demo_repo(DEMO.parent / "billing_demo_git")           # dated demo history under examples/
        s, r = call(base, "POST", "/ingest", {"repo_path": str(hist_repo), "repo_name": "billing-demo-git", "architecture_file": "architecture.yaml",
                                              "requirement_files": ["requirements.md"], "git_history": True})
        if s == 403:
            print("[SKIP] history checks need /ingest (set ALLOWED_ROOTS).")
        else:
            check("history: git commits ingested (commits_added is 0 on a re-run: it is incremental)", s == 200 and bool(r.get("history", {}).get("head")), (s, r))
            P = urllib.parse.quote("src/billing/payments/processor.py")
            s, h = call(base, "GET", f"/history/file?path={P}")
            check("file history: processor.py changed 2x, first 2026-02-05, last 2026-03-15",
                  s == 200 and h["commit_count"] == 2 and h["first_commit_at"].startswith("2026-02-05") and h["last_commit_at"].startswith("2026-03-15"), (s, h))
            s, h = call(base, "GET", "/history/file?path=src/billing/utils.py")
            check("rename tracked: utils.py <- helpers.py", s == 200 and h["lineage"][-1] == "src/billing/helpers.py", (s, h))
            s, a = call(base, "GET", f"/history/file/as-of?path={P}&at=2026-02-10")
            check("as-of 2026-02-10 processor.py existed", s == 200 and a["existed"] is True, (s, a))
            s, w = call(base, "GET", "/history/changes?since=2026-03-01&until=2026-03-31")
            check("window March: 3 commits touching REQ-104 and REQ-110",
                  s == 200 and w["commit_count"] == 3 and {x["id"] for x in w["requirements_affected"]} == {"REQ-104", "REQ-110"}, (s, w))
            s, hs = call(base, "GET", "/history/hotspots?top=1")
            check("hotspot #1 is processor.py", s == 200 and hs["hotspots"][0]["path"] == "src/billing/payments/processor.py", (s, hs))
            s, rt = call(base, "GET", "/history/requirement/REQ-104")
            check("REQ-104 timeline: 3 commits, tests older than code", s == 200 and rt["commit_count"] == 3 and rt["tests_older_than_code"], (s, rt))

    bad = [n for ok, n in results if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} checks passed" + (f"; FAILED: {bad}" if bad else " - everything works"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

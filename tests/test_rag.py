import shutil
import pytest
import yaml
from fastapi.testclient import TestClient
from codegraph import MemoryStore, Ref, ingest
from codegraph.api import create_app
from codegraph.demo_history import build_demo_repo
from codegraph.rag import RagService, tokens
from codegraph.rag_eval import DEFAULT_CASES, evaluate
from conftest import DEMO

PROC, GW, CHK, MODELS = ("src/billing/payments/processor.py", "src/billing/payments/gateway.py",
                         "src/orders/checkout.py", "src/billing/models.py")
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest.fixture()
def rag(graph):
    return RagService(graph[0])


def paths(res):
    return [f["path"] for f in res["files"]]


def test_tokenizer_normalises_word_forms_and_drops_ids():
    assert len(set(tokens("retries retried retrying retry"))) == 1
    assert len(set(tokens("charge charges charging charged"))) == 1
    assert tokens("idempotent")[0] == tokens("idempotency")[0]
    assert tokens("REQ-104 ADR-008") == []                      # ids are structure, not search text


def test_labeled_set_meets_quality_bar_without_history(rag):
    cases = yaml.safe_load(DEFAULT_CASES.read_text())["cases"]
    r = evaluate(rag, cases, has_history=False)
    failed = [x for x in r["rows"] if x["status"] in ("FAIL", "WARN")]
    assert not failed, failed
    assert r["hit@1"] == 1.0 and r["negatives_correct"] == 1.0 and r["positives"] == 10


@needs_git
def test_labeled_set_meets_quality_bar_with_history(tmp_path):
    repo = build_demo_repo(tmp_path / "d")
    s = MemoryStore()
    ingest(s, repo, "billing-demo", "architecture.yaml", requirement_files=["requirements.md"], git_history={})
    cases = yaml.safe_load(DEFAULT_CASES.read_text())["cases"]
    r = evaluate(RagService(s), cases, has_history=True)
    assert not [x for x in r["rows"] if x["status"] != "PASS"], r["rows"]
    assert r["positives"] == 11 and r["negatives"] == 3


def test_traversal_goes_question_to_requirement_to_code_to_file(rag):
    res = rag.query("prevent duplicate charges when a payment is retried")
    top = res["files"][0]
    assert top["path"] == PROC and top["role"] == "implementation"
    assert "billing.payments.processor.PaymentProcessor.chargeWithRetry" in top["symbols"]
    assert "REQ-104" in top["requirements"] and "comp:payment-processor" in top["components"]
    assert any("REQ-104" in r and "implemented by" in r for r in top["reasons"])          # explains the graph path
    assert {s["type"] for s in res["trace"]["seeds"]} >= {"Requirement", "Function"}
    assert top["score"] > 0.8 and all(f["score"] < top["score"] for f in res["files"][1:])


def test_architecture_decision_reaches_code_through_the_component(rag):
    res = rag.query("idempotency key architecture decision")
    assert ("ADR", "ADR-008") in {(s["type"], s["id"]) for s in res["trace"]["seeds"]}
    assert res["files"][0]["path"] == PROC
    assert res["context"]["adrs"][0]["id"] == "ADR-008"


def test_empty_modules_do_not_outrank_real_code(rag):
    res = rag.query("where does checkout trigger a payment")
    assert res["files"][0]["path"] == CHK and "src/orders/__init__.py" not in paths(res)


def test_tests_are_labelled_and_can_be_excluded(rag):
    res = rag.query("which test covers duplicate charges")
    assert res["files"][0]["path"] == "tests/test_processor.py" and res["files"][0]["role"] == "test"
    assert "tests/test_processor.py" not in paths(rag.query("which test covers duplicate charges", include_tests=False))


def test_call_graph_hops_add_related_files(rag):
    near = {f["path"]: f for f in rag.query("prevent duplicate charges when a payment is retried", hops=1)["files"]}
    far = rag.query("prevent duplicate charges when a payment is retried", hops=0)
    assert GW in near and near[GW]["role"] == "related" and any("is called by" in r or "calls" in r for r in near[GW]["reasons"])
    assert GW not in paths(far)                                                              # hops=0 turns the expansion off


def test_unimplemented_requirement_is_reported_not_guessed(rag):
    res = rag.query("refund support")
    assert res["files"] == [] and "REQ-120" in res["answer"]
    assert res["context"]["requirements"][0] == {"id": "REQ-120", "title": "Support refunds", "status": "Draft", "has_implementation": False}
    assert rag.query("kubernetes autoscaling policy")["files"] == []


def test_explicit_ids_are_certain_seeds(rag):
    res = rag.query("REQ-110")
    assert res["files"][0]["path"] == CHK and ("Requirement", "REQ-110") in {(s["type"], s["id"]) for s in res["trace"]["seeds"]}


def test_database_table_question_finds_the_model_and_writers(rag):
    res = rag.query("where is the charges table defined")
    assert res["files"][0]["path"] == MODELS
    assert any(f["path"] == PROC and f["role"] == "related" for f in res["files"])            # record() writes to it


def test_index_rebuilds_after_new_data_is_ingested(rag):
    s = rag.s
    assert rag.query("send email receipts to customers")["files"] == []
    s.upsert_node("File", {"path": "src/notify/receipts.py", "repo": "r"})
    s.upsert_node("Function", {"fqn": "notify.receipts.send_receipt_email", "name": "send_receipt_email", "file": "src/notify/receipts.py",
                               "summary": "notify.receipts.send_receipt_email(order) email a receipt to the customer"})
    assert rag.query("send email receipts to customers")["files"][0]["path"] == "src/notify/receipts.py"


class FakeLLM:
    def __init__(self, out):
        self.out, self.calls = out, []

    def json(self, system, user, **k):
        self.calls.append((system, user))
        if isinstance(self.out, Exception):
            raise self.out
        return self.out


def test_llm_answer_is_grounded_and_cannot_invent_files(rag):
    llm = FakeLLM({"answer": "Look at processor.py; it holds the retry logic.", "confidence": "high",
                   "files": ["src/invented/magic.py", PROC]})
    res = rag.query("prevent duplicate charges when a payment is retried", llm=llm)
    assert res["llm_used"] is True and res["answer"].startswith("Look at processor.py")
    assert res["llm_dropped_unknown_files"] == ["src/invented/magic.py"]
    assert "src/invented/magic.py" not in paths(res) and res["files"][0]["path"] == PROC
    sent = llm.calls[0][1]
    assert PROC in sent and "kubernetes" not in sent                                          # only retrieved context goes to the LLM


def test_llm_failure_falls_back_to_the_deterministic_answer(rag):
    res = rag.query("which file integrates with Stripe", llm=FakeLLM(RuntimeError("rate limited")))
    assert res["llm_used"] is False and "rate limited" in res["llm_error"] and res["answer"].startswith("Most applicable: " + GW)


def test_llm_is_not_called_when_nothing_matches(rag):
    llm = FakeLLM({"answer": "x", "files": []})
    assert rag.query("kubernetes autoscaling policy", llm=llm)["files"] == [] and llm.calls == []


@needs_git
def test_temporal_enrichment_and_deleted_files(tmp_path):
    repo = build_demo_repo(tmp_path / "d")
    s = MemoryStore()
    ingest(s, repo, "billing-demo", "architecture.yaml", requirement_files=["requirements.md"], git_history={})
    r = RagService(s)
    res = r.query("what changed recently in the retry logic")
    top = res["files"][0]
    assert top["path"] == PROC and top["last_commit_at"].startswith("2026-03-15") and top["last_author"] == "Asha Rao" and top["commit_count"] == 2
    assert any(r.startswith("commit ") and "REQ-104" in r for r in top["reasons"])             # commit messages are searched and traversed
    assert "src/billing/temp_debug.py" not in paths(r.query("temporary debug dump helper"))     # deleted files are never suggested


def test_rag_api(graph, monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "groq"); monkeypatch.delenv("GROQ_API_KEY", raising=False)
    c = TestClient(create_app(graph[0]))
    r = c.post("/rag/query", json={"query": "which file integrates with Stripe"}).json()
    assert r["files"][0]["path"] == GW and r["files"][0]["reasons"] and r["llm_used"] is False
    assert c.get("/rag/query", params={"q": "legacy helper function"}).json()["files"][0]["path"] == "src/billing/utils.py"
    assert c.post("/rag/query", json={"query": "x"}).status_code == 422                       # too short
    assert c.post("/rag/query", json={"query": "legacy helper", "hops": 5}).status_code == 422
    r = c.post("/rag/query", json={"query": "which file integrates with Stripe", "synthesize": True}).json()
    assert "GROQ_API_KEY" in r["llm_error"] and r["files"][0]["path"] == GW                    # degrades gracefully, still answers

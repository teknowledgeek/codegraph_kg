import pytest
from codegraph import GraphService, MemoryStore, OntologyError, Ref
from codegraph.extract import LLMRequirementExtractor, load_extraction
from codegraph.linking import CosineVerifier, implicit_link
from codegraph.store.base import NodeNotFound

F = "billing.payments.processor.PaymentProcessor.chargeWithRetry"


def test_ontology_rejects_invalid_writes():
    s = MemoryStore()
    with pytest.raises(OntologyError):
        s.upsert_node("Requirement", {"id": "R-1"})                       # missing title
    a = s.upsert_node("Requirement", {"id": "R-1", "title": "t"})
    b = s.upsert_node("BusinessGoal", {"id": "G-1", "title": "g"})
    with pytest.raises(OntologyError):
        s.upsert_edge(b, "REFINES", a)                                    # wrong direction
    with pytest.raises(OntologyError):
        s.upsert_edge(a, "NOPE", b)
    with pytest.raises(NodeNotFound):
        s.upsert_edge(a, "REFINES", Ref("BusinessGoal", "G-404"))


def test_ingest_builds_all_three_layers(graph):
    s, r = graph
    st = s.stats()
    assert st["nodes"]["Requirement"] == 4 and st["nodes"]["ADR"] == 1 and st["nodes"]["Component"] == 4
    assert st["nodes"]["Function"] >= 5 and st["nodes"]["TestCase"] == 1 and st["nodes"]["DatabaseTable"] == 1
    fn = s.get(Ref("Function", F))
    assert fn["file"] == "src/billing/payments/processor.py" and fn["start_line"] > 0 and fn["complexity"] >= 4
    # explicit marker (docstring) + path-glob architecture mapping + CALLS resolution
    assert s.has_edge(Ref("Function", F), "IMPLEMENTS_REQ", Ref("Requirement", "REQ-104"))
    assert s.has_edge(Ref("Function", F), "IMPLEMENTS_ARCH", Ref("Component", "comp:payment-processor"))
    assert s.has_edge(Ref("Function", F), "CALLS", Ref("Function", "billing.payments.processor.PaymentProcessor.record"))
    assert s.has_edge(Ref("Function", "billing.payments.processor.PaymentProcessor.record"), "WRITES", Ref("DatabaseTable", "charges"))
    assert s.has_edge(Ref("Function", "orders.checkout.checkout"), "IMPLEMENTS_REQ", Ref("Requirement", "REQ-110"))   # comment marker


def test_traceability(graph):
    s, _ = graph
    t = GraphService(s).traceability("REQ-104")
    assert [a["id"] for a in t["adrs"]] == ["ADR-008"]
    assert len(t["acceptance_criteria"]) == 2 and t["goals"][0]["id"] == "GOAL-1"
    assert F in {i["fqn"] for i in t["implementations"]}
    assert t["tests"][0]["fqn"].endswith("test_duplicate_charge_ignored")


def test_impact_analysis(graph):
    s, _ = graph
    r = GraphService(s).impact(F)
    assert {x["id"] for x in r["requirements"]} == {"REQ-104", "REQ-110"}       # REQ-110 via caller checkout()
    assert {c["fqn"] for c in r["callers"]} == {"orders.checkout.checkout"}
    assert r["api_contracts"][0]["id"] == "api:charges.create"
    assert r["tests_to_run"] == ["tests.test_processor.test_duplicate_charge_ignored"]


def test_drift_detection(graph):
    s, _ = graph
    d = GraphService(s).drift()
    assert [(x["from_component"], x["to_component"]) for x in d] == [("comp:checkout", "comp:payment-processor")]
    # declaring the dependency in the architecture layer removes the violation
    s.upsert_edge(Ref("Component", "comp:checkout"), "DEPENDS_ON", Ref("Component", "comp:payment-processor"))
    assert GraphService(s).drift() == []


def test_orphans(graph):
    s, _ = graph
    o = GraphService(s).orphans()
    assert "REQ-104" not in {r["id"] for r in o["requirements_without_tests"]}
    assert {"REQ-105", "REQ-110", "REQ-120"} <= {r["id"] for r in o["requirements_without_tests"]}
    assert [r["id"] for r in o["requirements_without_implementation"]] == ["REQ-120"]
    assert [u["fqn"] for u in o["undocumented_code"]] == ["billing.utils.legacy_helper"]


def test_graphrag_context_is_bounded_and_grounded(graph):
    s, _ = graph
    c = GraphService(s).graphrag_context("REQ-104", hops=2)
    fqns = {x["fqn"] for x in c["snippets"]}
    assert "billing.utils.legacy_helper" not in fqns                              # no context pollution
    assert F in fqns and "billing.payments.gateway.StripeGateway.charge" in fqns
    assert any("def chargeWithRetry" in x["code"] for x in c["snippets"])
    assert "ADR-008" in c["prompt"] and "idempotency key" in c["prompt"]
    assert c["component_boundaries"][0]["depends_on"]


def test_unresolved_marker_becomes_visible_stub(tmp_path):
    from codegraph import ingest
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text('def f():\n    """Implements REQ-999."""\n')
    s = MemoryStore()
    ingest(s, tmp_path)
    assert GraphService(s).orphans()["unresolved_requirement_refs"] == ["REQ-999"]


def test_llm_extractor_and_implicit_linking():
    class FakeLLM:
        def json(self, system, user, **k):
            return {"goals": [], "requirements": [{"id": "REQ-7", "title": "Send email receipts", "criteria": ["Receipt emailed"]}], "adrs": []}
    s = MemoryStore()
    load_extraction(s, LLMRequirementExtractor(FakeLLM()).extract("free text ticket"))
    s.upsert_node("Function", {"fqn": "m.send_receipt_email", "name": "send_receipt_email", "file": "m.py",
                               "summary": "m.send_receipt_email(order) email a receipt to the customer"})
    s.upsert_node("Function", {"fqn": "m.compute_tax", "name": "compute_tax", "file": "m.py", "summary": "m.compute_tax(amount) vat rates"})
    made = implicit_link(s, CosineVerifier(0.2), k=2)
    assert [m["from"] for m in made] == ["m.send_receipt_email"]
    e = s.neighbors(Ref("Function", "m.send_receipt_email"), "IMPLEMENTS_REQ")[0].eprops
    assert e["source"] == "implicit-embedding" and 0 < e["confidence"] <= 1

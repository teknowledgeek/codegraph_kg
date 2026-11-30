import pytest
from fastapi.testclient import TestClient
from codegraph.api import create_app
from codegraph import MemoryStore
from conftest import DEMO

F = "billing.payments.processor.PaymentProcessor.chargeWithRetry"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("ALLOWED_ROOTS", str(DEMO))
    monkeypatch.delenv("API_KEY", raising=False)
    return TestClient(create_app(MemoryStore()))


def ingest(c):
    return c.post("/ingest", json={"repo_path": str(DEMO), "repo_name": "billing-demo", "architecture_file": "architecture.yaml",
                                   "requirement_files": ["requirements.md"], "reset": True})


def test_ingest_and_queries(client):
    r = ingest(client)
    assert r.status_code == 200 and r.json()["code"]["functions"] >= 5
    assert client.get("/stats").json()["nodes"]["Requirement"] == 4
    assert client.get("/traceability/REQ-104").json()["adrs"][0]["id"] == "ADR-008"
    imp = client.get("/impact/function", params={"fqn": F}).json()
    assert {x["id"] for x in imp["requirements"]} == {"REQ-104", "REQ-110"}
    assert len(client.get("/audit/drift").json()["violations"]) == 1
    assert "REQ-120" in {x["id"] for x in client.get("/audit/orphans").json()["requirements_without_tests"]}
    ctx = client.post("/graphrag/context", json={"requirement_id": "REQ-104"}).json()
    assert "ADR-008" in ctx["prompt"] and ctx["snippets"]
    node = client.get(f"/nodes/File/src/billing/models.py").json()
    assert node["node"]["path"] == "src/billing/models.py"


def test_errors_and_governance(client):
    ingest(client)
    assert client.get("/traceability/NOPE-1").status_code == 404
    assert client.put("/nodes/Requirement", json={"id": "X-1"}).status_code == 422
    bad = {"src": {"label": "BusinessGoal", "key": "GOAL-1"}, "rel": "REFINES", "dst": {"label": "Requirement", "key": "REQ-104"}}
    assert client.post("/edges", json=bad).status_code == 422
    ok = client.put("/nodes/Requirement", json={"id": "REQ-200", "title": "New"})
    assert ok.status_code == 200 and ok.json() == {"label": "Requirement", "key": "REQ-200"}


def test_ingest_path_is_sandboxed(client, tmp_path):
    r = client.post("/ingest", json={"repo_path": str(tmp_path)})
    assert r.status_code == 403
    r = client.post("/ingest", json={"repo_path": str(DEMO), "architecture_file": "../../../etc/passwd"})
    assert r.status_code == 403


def test_ingest_disabled_without_allowed_roots(monkeypatch):
    monkeypatch.delenv("ALLOWED_ROOTS", raising=False)
    c = TestClient(create_app(MemoryStore()))
    assert c.post("/ingest", json={"repo_path": str(DEMO)}).status_code == 403


def test_api_key(monkeypatch):
    monkeypatch.setenv("API_KEY", "s3cret")
    c = TestClient(create_app(MemoryStore()))
    assert c.get("/health").status_code == 200
    assert c.get("/stats").status_code == 401
    assert c.get("/stats", headers={"X-API-Key": "s3cret"}).status_code == 200

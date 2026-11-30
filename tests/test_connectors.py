from types import SimpleNamespace as NS
import pytest
from fastapi.testclient import TestClient
from codegraph import MemoryStore, Ref
from codegraph.api import create_app
from codegraph.llm import GroqLLM, make_llm
from codegraph.store.neo4j_store import Neo4jStore


def fake_groq(*replies):
    calls = []
    def create(**kw):
        calls.append(kw)
        return NS(choices=[NS(message=NS(content=replies[min(len(calls) - 1, len(replies) - 1)]))])
    g = GroqLLM.__new__(GroqLLM)
    g.model, g.client = "m", NS(chat=NS(completions=NS(create=create)))
    return g, calls


def test_groq_json_mode_and_retry():
    g, calls = fake_groq("not json at all", '```json\n{"a": 1}\n```')
    assert g.json("sys", "user") == {"a": 1}
    assert len(calls) == 2 and calls[0]["response_format"] == {"type": "json_object"} and calls[0]["temperature"] == 0
    g, _ = fake_groq("nope", "still nope")
    with pytest.raises(ValueError):
        g.json("s", "u")


def test_make_llm_selection(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        make_llm()
    monkeypatch.setenv("LLM_PROVIDER", "nope")
    with pytest.raises(ValueError):
        make_llm()


def test_neo4j_store_generates_expected_cypher():
    log = []
    s = Neo4jStore.__new__(Neo4jStore)
    s._db = None
    rows = {"MATCH (n:Function": [{"p": {"fqn": "a.b"}}]}

    def run(q, **p):
        log.append((q, p))
        if "RETURN type(r)" in q:
            return [{"rel": "CALLS", "label": "Function", "props": {"fqn": "x.y"}, "ep": {"confidence": 1.0}}]
        if "min(length(p))" in q:
            return [{"label": "Function", "props": {"fqn": "x.y"}, "d": 2}]
        return rows["MATCH (n:Function"] if q.startswith("MATCH (n:Function") else []
    s._run = run
    a, b = Ref("Function", "a.b"), Ref("Requirement", "R-1")
    s._put_node(a, {"fqn": "a.b", "name": "b"})
    s._put_edge(a, "IMPLEMENTS_REQ", b, {"confidence": 1.0})
    assert log[0][0] == "MERGE (n:Function {fqn: $key}) SET n += $props"
    assert log[1][0] == ("MATCH (a:Function {fqn: $sk}), (b:Requirement {id: $dk}) "
                         "MERGE (a)-[r:IMPLEMENTS_REQ]->(b) SET r += $props")
    n = s.neighbors(a, "CALLS", "in")[0]
    assert "<-[r:CALLS]-" in log[-1][0] and n.ref == Ref("Function", "x.y") and n.eprops["confidence"] == 1.0
    assert s.traverse(a, "CALLS", "out", 2) == {Ref("Function", "x.y"): 2}
    assert "-[:CALLS*1..2]->" in log[-1][0]
    with pytest.raises(ValueError):
        s.traverse(a, "CALLS; MATCH (n) DETACH DELETE n //", "out", 2)       # no injection through rel names


def test_health_deps_endpoint(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    c = TestClient(create_app(MemoryStore()))
    assert c.get("/health/deps").json()["store"]["status"] == "ok"
    monkeypatch.setenv("LLM_PROVIDER", "groq"); monkeypatch.delenv("GROQ_API_KEY", raising=False)
    r = c.get("/health/deps", params={"llm": True}).json()
    assert r["llm"]["status"] == "error" and "GROQ_API_KEY" in r["llm"]["error"]


def test_neo4j_accepts_aura_env_names(monkeypatch):
    seen = {}
    import types, sys
    fake = types.SimpleNamespace(GraphDatabase=types.SimpleNamespace(driver=lambda uri, auth, **kw: seen.update(uri=uri, auth=auth)))
    monkeypatch.setitem(sys.modules, "neo4j", fake)
    monkeypatch.delenv("NEO4J_USER", raising=False)
    monkeypatch.setenv("NEO4J_USERNAME", "aura-user"); monkeypatch.setenv("NEO4J_PASSWORD", "pw")
    monkeypatch.setenv("NEO4J_URI", "neo4j+s://abc.databases.neo4j.io")
    Neo4jStore()
    assert seen == {"uri": "neo4j+s://abc.databases.neo4j.io", "auth": ("aura-user", "pw")}


def test_backend_inference(monkeypatch):
    from codegraph.store import backend_name
    for k in ("GRAPH_BACKEND", "NEO4J_URI", "NEO4J_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    assert backend_name() == "memory"
    monkeypatch.setenv("NEO4J_URI", "bolt://x"); monkeypatch.setenv("NEO4J_PASSWORD", "p")
    assert backend_name() == "neo4j"                       # credentials present -> no silent in-memory fallback
    monkeypatch.setenv("GRAPH_BACKEND", "memory")
    assert backend_name() == "memory"                      # explicit choice wins


def test_env_file_loaded_from_project_root(tmp_path, monkeypatch):
    import subprocess, sys, shutil
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    proj = tmp_path / "p"
    shutil.copytree(root / "codegraph", proj / "codegraph", ignore=shutil.ignore_patterns("__pycache__"))
    (proj / ".env").write_text("GRAPH_BACKEND=neo4j   # inline comment\nNEO4J_URI=bolt://localhost:7687\n")
    other = tmp_path / "elsewhere"; other.mkdir()
    code = f"import sys; sys.path.insert(0, r'{proj}'); import os, codegraph; print(os.getenv('GRAPH_BACKEND'), codegraph.ENV_FILE)"
    env = {k: v for k, v in __import__('os').environ.items() if not k.startswith(("GRAPH_", "NEO4J_"))}
    out = subprocess.run([sys.executable, "-c", code], cwd=other, capture_output=True, text=True, env=env).stdout.split()
    assert out[0] == "neo4j" and out[1].endswith(".env")


def test_ingest_report_and_stats_name_the_backend(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    c = TestClient(create_app(MemoryStore()))
    assert c.get("/stats").json()["backend"] == "MemoryStore"


def test_gitignore_protects_secrets():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    lines = {l.rstrip() for l in (root / ".gitignore").read_text().splitlines()}   # exact lines: .gitignore has no inline comments
    assert {".env", ".env.*", "!.env.example", "Neo4j-*.txt"} <= lines
    assert not [l for l in lines if l and not l.startswith("#") and " #" in l], "inline comment breaks a pattern"
    for l in (root / ".env.example").read_text().splitlines():          # template must contain no real secrets
        k, _, v = l.partition("=")
        if k.strip() in ("NEO4J_PASSWORD", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "API_KEY"):
            assert v.split("#")[0].strip() == ""


def test_friendly_errors_for_the_failures_seen_in_practice():
    import ssl
    from codegraph.store.neo4j_store import friendly_error
    # exact nesting produced by the neo4j driver for neo4j+s:// behind a TLS-intercepting proxy
    tls = RuntimeError("Unable to retrieve routing information")
    tls.__cause__ = ExceptionGroup("All routing table requests failed", [
        ssl.SSLCertVerificationError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate in certificate chain")])
    m = friendly_error(tls, "neo4j+s://x")
    assert "neo4j+ssc://" in m and "NEO4J_CA_CERT" in m
    refused = RuntimeError("Couldn't connect"); refused.__cause__ = ConnectionRefusedError("[WinError 10061] actively refused")
    assert "Nothing is listening" in friendly_error(refused, "bolt://localhost:7687")
    class AuthError(Exception): pass
    assert "Authentication failed" in friendly_error(AuthError("bad"), "u")


def test_ping_raises_short_error_without_driver_traceback():
    import ssl
    from codegraph.store.neo4j_store import Neo4jConnectionError
    s = Neo4jStore.__new__(Neo4jStore)
    s._uri, s._db = "neo4j+s://x", None
    def boom():
        raise ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")
    s._driver = NS(verify_connectivity=boom)
    with pytest.raises(Neo4jConnectionError) as ei:
        s.ping()
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_custom_ca_switches_scheme_and_enables_encryption(monkeypatch):
    import types, sys
    seen = {}
    fake = types.SimpleNamespace(GraphDatabase=types.SimpleNamespace(driver=lambda uri, auth, **kw: seen.update(uri=uri, kw=kw)),
                                 TrustCustomCAs=lambda *paths: ("CA", paths))
    monkeypatch.setitem(sys.modules, "neo4j", fake)
    monkeypatch.setenv("NEO4J_URI", "neo4j+s://abc.databases.neo4j.io"); monkeypatch.setenv("NEO4J_PASSWORD", "p")
    monkeypatch.setenv("NEO4J_CA_CERT", "C:/certs/ca.pem")
    Neo4jStore()
    assert seen["uri"] == "neo4j://abc.databases.neo4j.io"                 # driver rejects a custom CA with +s schemes
    assert seen["kw"]["encrypted"] is True and seen["kw"]["trusted_certificates"] == ("CA", ("C:/certs/ca.pem",))

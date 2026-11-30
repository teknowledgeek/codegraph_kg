"""FastAPI service.  Run:  uvicorn codegraph.api:app --reload
Env: GRAPH_BACKEND=memory|neo4j, NEO4J_URI/USER/PASSWORD, API_KEY (optional), ALLOWED_ROOTS (dirs /ingest may read),
     LLM_PROVIDER=groq|anthropic + GROQ_API_KEY / ANTHROPIC_API_KEY (only when extractor="llm" or linker="llm")."""
from __future__ import annotations
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from .ingest import ingest
from .ontology import EDGE_TYPES, NODE_TYPES, OntologyError, cypher_constraints, describe
from .queries import GraphService
from .rag import RagService
from .temporal import TemporalService
from .store import GraphStore, make_store
from .store.base import NodeNotFound, Ref


class RefIn(BaseModel):
    label: str
    key: str


class EdgeIn(BaseModel):
    src: RefIn
    rel: str
    dst: RefIn
    props: dict[str, Any] = {}


class OpenAPIIn(BaseModel):
    service_id: str
    file: str


class IngestIn(BaseModel):
    repo_path: str
    repo_name: str | None = None
    architecture_file: str | None = None
    openapi_files: list[OpenAPIIn] = []
    requirement_files: list[str] = []
    extractor: str = Field("markdown", pattern="^(markdown|llm)$")
    source_roots: list[str] = ["src"]
    implicit_linking: bool = False
    linker: str = Field("embedding", pattern="^(embedding|llm)$")
    min_confidence: float = Field(0.5, ge=0, le=1)
    reset: bool = False
    git_history: bool = False                 # build the temporal layer (Commit nodes + CHANGED_IN edges with timestamps)
    max_commits: int = Field(1000, ge=1, le=100000)
    history_since: str | None = None          # e.g. "2026-01-01"


class RagIn(BaseModel):
    query: str = Field(..., min_length=2, max_length=1000)
    top_files: int = Field(5, ge=1, le=25)
    seeds: int = Field(12, ge=1, le=50)
    hops: int = Field(1, ge=0, le=2)                 # CALLS-neighbourhood depth around matched functions
    include_tests: bool = True
    min_score: float = Field(0.3, ge=0, le=1)
    synthesize: bool = False                          # let the LLM (Groq/Anthropic) write the answer, grounded in the retrieved files


class ContextIn(BaseModel):
    requirement_id: str
    hops: int = Field(2, ge=1, le=4)
    max_snippets: int = Field(12, ge=1, le=40)
    max_lines: int = Field(60, ge=5, le=200)


def _allowed_roots() -> list[Path]:
    return [Path(p).resolve() for p in os.getenv("ALLOWED_ROOTS", "").split(os.pathsep) if p]


def _safe(path: str, base: Path | None = None) -> Path:
    p = Path(path)
    p = (p if p.is_absolute() else (base or Path.cwd()) / p).resolve()
    roots = _allowed_roots()
    if not roots:
        raise HTTPException(403, "Ingestion disabled: set ALLOWED_ROOTS to the directories it may read")
    if not any(r == p or r in p.parents for r in roots):
        raise HTTPException(403, f"Path outside ALLOWED_ROOTS: {p}")
    return p


def create_app(store: GraphStore | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = store or make_store()
        yield
        app.state.store.close()

    app = FastAPI(title="Codebase Knowledge Graph", version="1.0.0", lifespan=lifespan)
    if store is not None:
        app.state.store = store           # usable immediately (e.g. TestClient without lifespan)

    def auth(x_api_key: str | None = Header(default=None)):
        key = os.getenv("API_KEY")
        if key and x_api_key != key:
            raise HTTPException(401, "Invalid or missing X-API-Key")

    def svc(request: Request) -> GraphService:
        return GraphService(request.app.state.store)

    def st(request: Request) -> GraphStore:
        return request.app.state.store

    def rsvc(request: Request) -> RagService:
        if getattr(request.app.state, "rag", None) is None:            # cached; its index rebuilds itself after each ingest
            request.app.state.rag = RagService(request.app.state.store)
        return request.app.state.rag

    def tsvc(request: Request) -> TemporalService:
        return TemporalService(request.app.state.store)

    @app.exception_handler(OntologyError)
    async def _onto(_: Request, e: OntologyError):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": str(e)}, status_code=422)

    @app.exception_handler(NodeNotFound)
    async def _nf(_: Request, e: NodeNotFound):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": str(e.args[0])}, status_code=404)

    guard = [Depends(auth)]

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/health/deps", dependencies=guard)
    def health_deps(llm: bool = False, s: GraphStore = Depends(st)):
        """Checks the graph database; add ?llm=true to also make one tiny LLM call (uses tokens)."""
        out: dict = {}
        try:
            out["store"] = {"status": "ok", **s.ping()}
        except Exception as e:
            out["store"] = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        if llm:
            try:
                from .llm import make_llm
                m = make_llm()
                m.json('Reply with the JSON {"ok": true}', "ping")
                out["llm"] = {"status": "ok", "provider": type(m).__name__, "model": m.model}
            except Exception as e:
                out["llm"] = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        return out

    @app.get("/ontology", dependencies=guard)
    def ontology():
        return describe()

    @app.get("/ontology/cypher", dependencies=guard)
    def ontology_cypher():
        return {"constraints": cypher_constraints()}

    @app.get("/stats", dependencies=guard)
    def stats(s: GraphStore = Depends(st)):
        return {"backend": type(s).__name__, **s.stats()}

    @app.post("/ingest", dependencies=guard)
    def do_ingest(body: IngestIn, s: GraphStore = Depends(st)):
        root = _safe(body.repo_path)
        arch = _safe(body.architecture_file, root) if body.architecture_file else None
        reqs = [_safe(f, root) for f in body.requirement_files]
        oas = [(o.service_id, _safe(o.file, root)) for o in body.openapi_files]
        extractor = verifier = None
        if body.extractor == "llm" or (body.implicit_linking and body.linker == "llm"):
            from .llm import make_llm
            llm = make_llm()
            if body.extractor == "llm":
                from .extract import LLMRequirementExtractor
                extractor = LLMRequirementExtractor(llm)
        implicit = None
        if body.implicit_linking:
            from .linking import CosineVerifier, LLMVerifier
            verifier = LLMVerifier(llm) if body.linker == "llm" else CosineVerifier()
            implicit = {"verifier": verifier, "min_conf": body.min_confidence}
        gh = {"max_commits": body.max_commits, "since": body.history_since} if body.git_history else None
        return ingest(s, root, body.repo_name, arch, oas, reqs, extractor, tuple(body.source_roots), implicit, body.reset, gh)

    @app.get("/nodes/{label}", dependencies=guard)
    def list_nodes(label: str, limit: int = Query(100, ge=1, le=1000), s: GraphStore = Depends(st)):
        if label not in NODE_TYPES:
            raise HTTPException(404, f"Unknown label {label}")
        return s.nodes(label)[:limit]

    @app.get("/nodes/{label}/{key:path}", dependencies=guard)
    def get_node(label: str, key: str, s: GraphStore = Depends(st)):
        if label not in NODE_TYPES:
            raise HTTPException(404, f"Unknown label {label}")
        node = s.get(Ref(label, key))
        if node is None:
            raise HTTPException(404, f"{label} '{key}' not found")
        ref = Ref(label, key)
        return {"node": node,
                "out": [{"rel": n.rel, "to": n.ref.to_dict(), "props": n.eprops} for n in s.neighbors(ref, None, "out")],
                "in": [{"rel": n.rel, "from": n.ref.to_dict(), "props": n.eprops} for n in s.neighbors(ref, None, "in")]}

    @app.put("/nodes/{label}", dependencies=guard)
    def upsert_node(label: str, props: dict[str, Any], s: GraphStore = Depends(st)):
        return s.upsert_node(label, props).to_dict()

    @app.post("/edges", dependencies=guard)
    def add_edge(e: EdgeIn, s: GraphStore = Depends(st)):
        s.upsert_edge(Ref(**e.src.model_dump()), e.rel, Ref(**e.dst.model_dump()), e.props)
        return {"ok": True}

    @app.get("/traceability/{req_id}", dependencies=guard)
    def traceability(req_id: str, g: GraphService = Depends(svc)):
        return g.traceability(req_id)

    @app.get("/impact/function", dependencies=guard)
    def impact(fqn: str, depth: int = Query(3, ge=1, le=6), g: GraphService = Depends(svc)):
        return g.impact(fqn, depth)

    @app.get("/audit/drift", dependencies=guard)
    def drift(g: GraphService = Depends(svc)):
        return {"violations": g.drift()}

    @app.get("/audit/orphans", dependencies=guard)
    def orphans(g: GraphService = Depends(svc)):
        return g.orphans()

    @app.post("/graphrag/context", dependencies=guard)
    def context(body: ContextIn, g: GraphService = Depends(svc)):
        return g.graphrag_context(body.requirement_id, body.hops, body.max_snippets, body.max_lines)

    # ---------------- RAG: question -> applicable files ----------------
    @app.post("/rag/query", dependencies=guard)
    def rag_query(body: RagIn, r: RagService = Depends(rsvc)):
        llm, err = None, None
        if body.synthesize:
            try:
                from .llm import make_llm
                llm = make_llm()
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
        res = r.query(body.query, body.top_files, body.seeds, body.hops, body.include_tests, body.min_score, llm)
        if err:
            res["llm_error"] = err
        return res

    @app.get("/rag/query", dependencies=guard)
    def rag_query_get(q: str = Query(..., min_length=2, max_length=1000), top_files: int = Query(5, ge=1, le=25),
                      include_tests: bool = True, r: RagService = Depends(rsvc)):
        return r.query(q, top_files, include_tests=include_tests)

    # ---------------- temporal graph ----------------
    def _dates(**kw):
        from .temporal import to_epoch
        try:
            return {k: to_epoch(v) for k, v in kw.items()}
        except ValueError:
            raise HTTPException(422, "Dates must be ISO 8601 (2026-03-01 or 2026-03-01T10:00:00+05:30) or epoch seconds")

    @app.get("/history/file", dependencies=guard)
    def history_file(path: str, limit: int = Query(50, ge=1, le=1000), follow_renames: bool = True, t: TemporalService = Depends(tsvc)):
        return t.file_history(path, limit, follow_renames)

    @app.get("/history/file/as-of", dependencies=guard)
    def history_as_of(path: str, at: str, t: TemporalService = Depends(tsvc)):
        _dates(at=at)
        return t.file_as_of(path, at)

    @app.get("/history/commit/{sha}", dependencies=guard)
    def history_commit(sha: str, t: TemporalService = Depends(tsvc)):
        try:
            return t.commit(sha)
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.get("/history/changes", dependencies=guard)
    def history_changes(since: str | None = None, until: str | None = None, path_prefix: str | None = None,
                        limit: int = Query(200, ge=1, le=2000), t: TemporalService = Depends(tsvc)):
        _dates(since=since, until=until)
        return t.changes(since, until, path_prefix, limit)

    @app.get("/history/hotspots", dependencies=guard)
    def history_hotspots(top: int = Query(10, ge=1, le=100), since: str | None = None, t: TemporalService = Depends(tsvc)):
        _dates(since=since)
        return {"hotspots": t.hotspots(top, since)}

    @app.get("/history/cochange", dependencies=guard)
    def history_cochange(path: str, min_support: int = Query(2, ge=1), top: int = Query(10, ge=1, le=100), t: TemporalService = Depends(tsvc)):
        return t.cochange(path, min_support, top)

    @app.get("/history/requirement/{req_id}", dependencies=guard)
    def history_requirement(req_id: str, t: TemporalService = Depends(tsvc)):
        return t.requirement_timeline(req_id)

    return app


app = create_app()

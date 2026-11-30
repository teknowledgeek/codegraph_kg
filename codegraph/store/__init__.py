import logging, os
from .base import GraphStore, Ref, Neighbor, NodeNotFound
from .memory import MemoryStore

log = logging.getLogger("uvicorn.error")


def backend_name(explicit: str | None = None) -> str:
    """GRAPH_BACKEND=memory|neo4j wins. If unset, Neo4j is used when NEO4J_URI and NEO4J_PASSWORD are set."""
    b = (explicit or os.getenv("GRAPH_BACKEND") or "").lower()
    if b:
        return b
    return "neo4j" if os.getenv("NEO4J_URI") and os.getenv("NEO4J_PASSWORD") else "memory"


def make_store(backend: str | None = None) -> GraphStore:
    """Memgraph also speaks Bolt but uses different constraint syntax."""
    backend = backend_name(backend)
    if backend == "neo4j":
        from .neo4j_store import Neo4jStore
        s = Neo4jStore()
        info = s.ping()                                  # fail fast and loudly if unreachable
        s.ensure_schema()
        log.warning("Graph backend: Neo4j %s (database=%s). Ingested data is written to Neo4j.", info["uri"], info["database"])
        return s
    log.warning("Graph backend: IN-MEMORY. Nothing is written to Neo4j and data is lost on restart. "
                "Set GRAPH_BACKEND=neo4j (and the NEO4J_* variables) in .env to use Neo4j.")
    return MemoryStore()

"""End-to-end ingestion: architecture -> requirements -> code -> cross-layer linking."""
from __future__ import annotations
import fnmatch
from pathlib import Path
from .extract import (MarkdownRequirementExtractor, extract_git_history, extract_python, load_architecture_file, load_extraction, load_openapi)
from .extract.architecture import ensure_requirement
from .linking import implicit_link
from .store.base import GraphStore, Ref


def _map_to_components(store: GraphStore) -> int:
    """Deterministic IMPLEMENTS_ARCH: most specific (longest) glob in a component's `paths` wins."""
    rules = [(pat, c["id"]) for c in store.nodes("Component") for pat in (c.get("paths") or [])]
    if not rules:
        return 0

    def match(path: str):
        hits = [(len(p), cid) for p, cid in rules if fnmatch.fnmatch(path, p)]
        return max(hits)[1] if hits else None

    n = 0
    for f in store.nodes("File"):
        if f.get("exists") is False:                      # deleted / renamed-away paths kept only for history
            continue
        cid = match(f["path"])
        if cid:
            store.upsert_edge(Ref("File", f["path"]), "IMPLEMENTS_ARCH", Ref("Component", cid), {"source": "path-glob"})
            n += 1
    for label in ("Class", "Function"):
        for node in store.nodes(label):
            cid = match(node["file"])
            if cid:
                store.upsert_edge(Ref(label, node["fqn"]), "IMPLEMENTS_ARCH", Ref("Component", cid), {"source": "path-glob"})
                n += 1
    return n


def _derive_test_links(store: GraphStore) -> int:
    n = 0
    for t in store.nodes("TestCase"):
        tref = Ref("TestCase", t["fqn"])
        for callee in store.neighbors(tref, "CALLS"):
            if not store.has_edge(tref, "VERIFIES", callee.ref):
                store.upsert_edge(tref, "VERIFIES", callee.ref, {"confidence": 0.8, "source": "static-call"})
            for req in store.neighbors(callee.ref, "IMPLEMENTS_REQ"):
                if not store.has_edge(tref, "VERIFIES", req.ref):      # never overwrite explicit markers
                    store.upsert_edge(tref, "VERIFIES", req.ref, {"confidence": 0.7, "source": "inferred"})
                    n += 1
    return n


def ingest(store: GraphStore, repo_path, repo_name: str | None = None, architecture_file=None, openapi_files=(),
           requirement_files=(), extractor=None, source_roots=("src",), implicit: dict | None = None,
           reset: bool = False, git_history: dict | None = None) -> dict:
    root = Path(repo_path).resolve()
    repo_name = repo_name or root.name
    rel = lambda p: Path(p) if Path(p).is_absolute() else root / p
    if reset:
        store.clear()
    store.ensure_schema()
    report: dict = {"repo": repo_name, "backend": type(store).__name__}
    if architecture_file:
        report["architecture"] = load_architecture_file(store, rel(architecture_file))
        report["openapi_operations"] = sum(load_openapi(store, sid, rel(f)) for sid, f in openapi_files)
    ex = extractor or MarkdownRequirementExtractor()
    report["requirements"] = [load_extraction(store, ex.extract(rel(f).read_text())) for f in requirement_files]
    code = extract_python(store, root, repo_name, tuple(source_roots))
    for m in code.markers:
        rref = ensure_requirement(store, m.req_id)
        rel_name = "IMPLEMENTS_REQ" if m.kind == "implements" else "VERIFIES"
        store.upsert_edge(m.ref, rel_name, rref, {"confidence": 1.0, "source": "marker"})
    report["code"] = {k: getattr(code, k) for k in ("files", "classes", "functions", "tests", "calls", "tables")} | {"errors": code.errors}
    if git_history is not None:                           # {} = defaults; {"max_commits": 500, "since": "2026-01-01"}
        report["history"] = extract_git_history(store, root, repo_name, **git_history)
    report["implements_arch_edges"] = _map_to_components(store)
    report["inferred_test_links"] = _derive_test_links(store)
    if implicit:
        report["implicit_links"] = implicit_link(store, **implicit)
    report["stats"] = store.stats()
    return report

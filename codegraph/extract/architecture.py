"""Architecture-as-code -> Design layer. Reads a compact architecture.yaml (C4-style) and OpenAPI specs.
Structurizr/PlantUML/Terraform parsers can be added as extra functions emitting the same graph shapes."""
from __future__ import annotations
import json
from pathlib import Path
import yaml
from ..store.base import GraphStore, Ref


def _find(store: GraphStore, id_: str, labels) -> Ref | None:
    for l in labels:
        r = Ref(l, id_)
        if store.get(r) is not None:
            return r
    return None


def ensure_requirement(store: GraphStore, rid: str) -> Ref:
    ref = Ref("Requirement", rid)
    if store.get(ref) is None:      # visible traceability gap instead of silently dropping the link
        store.upsert_node("Requirement", {"id": rid, "title": "(unresolved reference)", "status": "unresolved"})
    return ref


def load_architecture(store: GraphStore, data: dict) -> dict:
    pending, warnings, c = [], [], {"systems": 0, "services": 0, "components": 0, "contracts": 0, "adrs": 0}
    for ct in data.get("contracts", []):
        store.upsert_node("APIContract", {"id": ct["id"], "name": ct.get("name", ct["id"]),
                                          "kind": ct.get("kind", "api"), "spec": ct.get("spec")})
        c["contracts"] += 1
    for sy in data.get("systems", []):
        sref = store.upsert_node("System", {"id": sy["id"], "name": sy["name"], "kind": sy.get("kind", "system")})
        c["systems"] += 1
        for sv in sy.get("services", []):
            svref = store.upsert_node("Service", {"id": sv["id"], "name": sv["name"], "kind": sv.get("kind", "service")})
            store.upsert_edge(sref, "CONTAINS", svref)
            c["services"] += 1
            for rel, key in (("EXPOSES", "exposes"), ("CONSUMES", "consumes")):
                for cid in sv.get(key, []):
                    if store.get(Ref("APIContract", cid)) is None:
                        store.upsert_node("APIContract", {"id": cid, "name": cid, "kind": "api"})
                        c["contracts"] += 1
                    store.upsert_edge(svref, rel, Ref("APIContract", cid))
            for d in sv.get("depends_on", []):
                pending.append((svref, "DEPENDS_ON", d, ("Service",)))
            for cp in sv.get("components", []):
                cref = store.upsert_node("Component", {"id": cp["id"], "name": cp["name"], "service": sv["id"],
                                                       "description": cp.get("description", ""), "paths": cp.get("paths", [])})
                store.upsert_edge(svref, "CONTAINS", cref)
                c["components"] += 1
                for d in cp.get("depends_on", []):
                    pending.append((cref, "DEPENDS_ON", d, ("Component",)))
                for rid in cp.get("satisfies", []):
                    store.upsert_edge(cref, "SATISFIES", ensure_requirement(store, rid))
    for adr in data.get("adrs", []):
        aref = store.upsert_node("ADR", {"id": adr["id"], "title": adr["title"], "decision": adr.get("decision", ""),
                                         "status": adr.get("status", "accepted")})
        c["adrs"] += 1
        for t in adr.get("constrains", []):
            pending.append((aref, "CONSTRAINS", t, ("Component", "Service")))
    for src, rel, tid, labels in pending:
        tgt = _find(store, tid, labels)
        if tgt is None:
            warnings.append(f"{rel}: target '{tid}' not found for {src.key}")
        else:
            store.upsert_edge(src, rel, tgt)
    return {**c, "warnings": warnings}


def load_architecture_file(store: GraphStore, path) -> dict:
    return load_architecture(store, yaml.safe_load(Path(path).read_text()) or {})


def load_openapi(store: GraphStore, service_id: str, path) -> int:
    """Each OpenAPI operation becomes an APIContract exposed by the service."""
    p = Path(path)
    spec = json.loads(p.read_text()) if p.suffix == ".json" else yaml.safe_load(p.read_text())
    svc = Ref("Service", service_id)
    if store.get(svc) is None:
        raise ValueError(f"Service '{service_id}' not found; load the architecture first")
    n = 0
    for route, ops in (spec.get("paths") or {}).items():
        for method, op in ops.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            cid = f"api:{method.upper()} {route}"
            ref = store.upsert_node("APIContract", {"id": cid, "name": f"{method.upper()} {route}", "kind": "api",
                                                    "spec": (op or {}).get("summary", "")})
            store.upsert_edge(svc, "EXPOSES", ref)
            n += 1
    return n

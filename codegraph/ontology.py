"""Unified ontology: Intent (requirements) -> Design (architecture) -> Implementation (code).
Every node/edge written to any store is validated against this module."""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum


class OntologyError(ValueError):
    pass


class Layer(str, Enum):
    INTENT = "intent"
    DESIGN = "design"
    IMPLEMENTATION = "implementation"


@dataclass(frozen=True)
class NodeType:
    label: str
    layer: Layer
    key: str                    # unique identity property
    required: tuple[str, ...]
    description: str


def _n(label, layer, key, required, desc):
    return label, NodeType(label, layer, key, tuple(required), desc)


NODE_TYPES: dict[str, NodeType] = dict([
    # --- Intent
    _n("BusinessGoal", Layer.INTENT, "id", ["id", "title"], "Strategic objective"),
    _n("Requirement", Layer.INTENT, "id", ["id", "title"], "Functional / non-functional requirement or user story"),
    _n("AcceptanceCriterion", Layer.INTENT, "id", ["id", "text"], "Testable condition for a requirement"),
    # --- Design
    _n("System", Layer.DESIGN, "id", ["id", "name"], "System or bounded context"),
    _n("Service", Layer.DESIGN, "id", ["id", "name"], "Deployable unit / container (kind: service|datastore|queue)"),
    _n("Component", Layer.DESIGN, "id", ["id", "name"], "Logical grouping within a service"),
    _n("APIContract", Layer.DESIGN, "id", ["id", "name"], "API operation or event schema (kind: api|event)"),
    _n("ADR", Layer.DESIGN, "id", ["id", "title"], "Architecture decision record"),
    # --- Implementation
    _n("Repository", Layer.IMPLEMENTATION, "name", ["name"], "Source repository"),
    _n("File", Layer.IMPLEMENTATION, "path", ["path", "repo"], "Source file"),
    _n("Class", Layer.IMPLEMENTATION, "fqn", ["fqn", "name", "file"], "Class / interface / struct"),
    _n("Function", Layer.IMPLEMENTATION, "fqn", ["fqn", "name", "file"], "Function or method"),
    _n("DatabaseTable", Layer.IMPLEMENTATION, "name", ["name"], "Persistence table / model"),
    _n("TestCase", Layer.IMPLEMENTATION, "fqn", ["fqn", "name", "file"], "Unit / integration / E2E test"),
    # --- Temporal anchor (git history)
    _n("Commit", Layer.IMPLEMENTATION, "sha", ["sha", "ts"], "Git commit: the time dimension (ts = epoch seconds UTC, committed_at = ISO 8601)"),
])

# rel -> allowed (source label, target label) pairs
EDGE_TYPES: dict[str, tuple[tuple[str, str], ...]] = {
    "REFINES": (("Requirement", "BusinessGoal"),),
    "HAS_CRITERION": (("Requirement", "AcceptanceCriterion"),),
    "CONSTRAINS": (("ADR", "Component"), ("ADR", "Service")),
    "SATISFIES": (("Component", "Requirement"),),
    "EXPOSES": (("Service", "APIContract"),),
    "CONSUMES": (("Service", "APIContract"),),
    "DEPENDS_ON": (("Component", "Component"), ("Service", "Service")),
    "CONTAINS": (("System", "Service"), ("Service", "Component"), ("Repository", "File"), ("Repository", "Commit")),
    "DEFINES": (("File", "Class"), ("File", "Function"), ("File", "TestCase"),
                ("File", "DatabaseTable"), ("Class", "Function")),
    "IMPLEMENTS_ARCH": (("File", "Component"), ("Class", "Component"), ("Function", "Component")),
    "IMPLEMENTS_REQ": (("Function", "Requirement"), ("Class", "Requirement")),
    "CALLS": (("Function", "Function"), ("TestCase", "Function")),
    "READS": (("Function", "DatabaseTable"),),
    "WRITES": (("Function", "DatabaseTable"),),
    "VERIFIES": (("TestCase", "Requirement"), ("TestCase", "Function")),
    # temporal: File -CHANGED_IN{ts,change_type,additions,deletions}-> Commit -HAS_PARENT-> Commit
    "CHANGED_IN": (("File", "Commit"),),
    "HAS_PARENT": (("Commit", "Commit"),),
    "REFERENCES": (("Commit", "Requirement"),),
    "RENAMED_FROM": (("File", "File"),),
}


def validate_node(label: str, props: dict) -> str:
    """Returns the name of the key property; raises OntologyError on violations."""
    nt = NODE_TYPES.get(label)
    if nt is None:
        raise OntologyError(f"Unknown node label '{label}'")
    missing = [p for p in nt.required if props.get(p) in (None, "")]
    if missing:
        raise OntologyError(f"{label} missing required properties: {missing}")
    if not isinstance(props[nt.key], str):
        raise OntologyError(f"{label}.{nt.key} must be a string")
    return nt.key


def validate_edge(src_label: str, rel: str, dst_label: str) -> None:
    allowed = EDGE_TYPES.get(rel)
    if allowed is None:
        raise OntologyError(f"Unknown relationship '{rel}'")
    if (src_label, dst_label) not in allowed:
        raise OntologyError(f"{rel} does not allow {src_label} -> {dst_label}; allowed: {list(allowed)}")


def cypher_constraints() -> list[str]:
    return [f"CREATE CONSTRAINT {l.lower()}_{t.key} IF NOT EXISTS FOR (n:{l}) REQUIRE n.{t.key} IS UNIQUE"
            for l, t in NODE_TYPES.items()]


def cypher_indexes() -> list[str]:
    """Range indexes for time-window queries."""
    return ["CREATE INDEX commit_ts IF NOT EXISTS FOR (c:Commit) ON (c.ts)"]


def describe() -> dict:
    return {"nodes": [{"label": t.label, "layer": t.layer.value, "key": t.key, "required": list(t.required),
                       "description": t.description} for t in NODE_TYPES.values()],
            "edges": [{"rel": r, "allowed": [list(p) for p in pairs]} for r, pairs in EDGE_TYPES.items()]}

from __future__ import annotations
import json
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from ..ontology import EDGE_TYPES, validate_edge, validate_node


class NodeNotFound(KeyError):
    pass


@dataclass(frozen=True)
class Ref:
    label: str
    key: str

    def to_dict(self) -> dict:
        return {"label": self.label, "key": self.key}


@dataclass
class Neighbor:
    rel: str
    ref: Ref
    props: dict
    eprops: dict


def clean_props(props: dict) -> dict:
    """Keep only primitives / lists of primitives (what graph DBs can store); JSON-encode the rest."""
    prim = (str, int, float, bool)
    out = {}
    for k, v in props.items():
        if v is None:
            continue
        if isinstance(v, prim):
            out[k] = v
        elif isinstance(v, (list, tuple, set)):
            out[k] = [x if isinstance(x, prim) else json.dumps(x, default=str) for x in v]
        else:
            out[k] = json.dumps(v, default=str)
    return out


class GraphStore(ABC):
    """Public API validates against the ontology; backends implement the underscore primitives."""

    # ---- validated public API
    def upsert_node(self, label: str, props: dict) -> Ref:
        key = validate_node(label, props)
        ref = Ref(label, props[key])
        self._put_node(ref, clean_props(props))
        return ref

    def upsert_edge(self, src: Ref, rel: str, dst: Ref, props: dict | None = None) -> None:
        validate_edge(src.label, rel, dst.label)
        for r in (src, dst):
            if self._get(r) is None:
                raise NodeNotFound(f"{r.label} '{r.key}' does not exist")
        self._put_edge(src, rel, dst, clean_props(props or {}))

    def get(self, ref: Ref) -> dict | None:
        return self._get(ref)

    def nodes(self, label: str) -> list[dict]:
        return self._nodes(label)

    def neighbors(self, ref: Ref, rel: str | None = None, direction: str = "out") -> list[Neighbor]:
        if rel is not None and rel not in EDGE_TYPES:
            raise ValueError(f"Unknown relationship '{rel}'")
        return self._neighbors(ref, rel, direction)

    def has_edge(self, src: Ref, rel: str, dst: Ref) -> bool:
        return any(n.ref == dst for n in self.neighbors(src, rel, "out"))

    def traverse(self, ref: Ref, rel: str, direction: str = "out", depth: int = 2) -> dict[Ref, int]:
        """Reachable nodes over `rel` with their minimum hop distance (excludes the start node)."""
        seen, q = {ref: 0}, deque([ref])
        while q:
            cur = q.popleft()
            if seen[cur] >= depth:
                continue
            for n in self.neighbors(cur, rel, direction):
                if n.ref not in seen:
                    seen[n.ref] = seen[cur] + 1
                    q.append(n.ref)
        seen.pop(ref)
        return seen

    # ---- backend primitives
    @abstractmethod
    def _put_node(self, ref: Ref, props: dict) -> None: ...
    @abstractmethod
    def _put_edge(self, src: Ref, rel: str, dst: Ref, props: dict) -> None: ...
    @abstractmethod
    def _get(self, ref: Ref) -> dict | None: ...
    @abstractmethod
    def _nodes(self, label: str) -> list[dict]: ...
    @abstractmethod
    def _neighbors(self, ref: Ref, rel: str | None, direction: str) -> list[Neighbor]: ...
    @abstractmethod
    def stats(self) -> dict: ...
    @abstractmethod
    def clear(self) -> None: ...

    def ensure_schema(self) -> None:
        pass

    def ping(self) -> dict:
        """Connectivity check; raises if the backend is unreachable."""
        return {"backend": type(self).__name__}

    def close(self) -> None:
        pass

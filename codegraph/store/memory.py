from __future__ import annotations
from collections import Counter
from .base import GraphStore, Neighbor, Ref


class MemoryStore(GraphStore):
    """In-process backend for dev, tests and small repos."""

    def __init__(self):
        self.clear()

    def clear(self):
        self._n: dict[Ref, dict] = {}
        self._out: dict[Ref, dict] = {}
        self._in: dict[Ref, dict] = {}

    def _put_node(self, ref, props):
        self._n.setdefault(ref, {}).update(props)

    def _put_edge(self, src, rel, dst, props):
        e = self._out.setdefault(src, {}).setdefault((rel, dst), {})
        e.update(props)
        self._in.setdefault(dst, {})[(rel, src)] = e

    def _get(self, ref):
        n = self._n.get(ref)
        return dict(n) if n is not None else None

    def _nodes(self, label):
        return [dict(v) for r, v in self._n.items() if r.label == label]

    def _neighbors(self, ref, rel, direction):
        adj = (self._out if direction == "out" else self._in).get(ref, {})
        return [Neighbor(r, other, dict(self._n[other]), dict(ep))
                for (r, other), ep in adj.items() if rel is None or r == rel]

    def stats(self):
        return {"nodes": dict(Counter(r.label for r in self._n)),
                "edges": dict(Counter(rel for adj in self._out.values() for (rel, _d) in adj))}

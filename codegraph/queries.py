"""High-value graph queries. Written against the store primitives so they run on any backend;
equivalent Cypher for large graphs is in cypher/queries.cypher."""
from __future__ import annotations
from pathlib import Path
from .store.base import GraphStore, NodeNotFound, Ref


class GraphService:
    def __init__(self, store: GraphStore):
        self.s = store

    # ---------- helpers
    def _need(self, ref: Ref) -> dict:
        n = self.s.get(ref)
        if n is None:
            raise NodeNotFound(f"{ref.label} '{ref.key}' not found")
        return n

    def _nb(self, ref, rel, d="out", label=None):
        return [n for n in self.s.neighbors(ref, rel, d) if label is None or n.ref.label == label]

    @staticmethod
    def _fn(n) -> dict:
        return {"fqn": n.ref.key, "file": n.props.get("file"), "start_line": n.props.get("start_line"),
                "end_line": n.props.get("end_line"), "kind": n.ref.label}

    def _service_of(self, comp: Ref):
        return [n.ref for n in self._nb(comp, "CONTAINS", "in", "Service")]

    # ---------- traceability: requirement -> design -> code -> tests
    def traceability(self, req_id: str) -> dict:
        req = Ref("Requirement", req_id)
        node = self._need(req)
        comps = self._nb(req, "SATISFIES", "in", "Component")
        impl = {}
        for n in self._nb(req, "IMPLEMENTS_REQ", "in"):
            impl[n.ref.key] = {**self._fn(n), "via": "IMPLEMENTS_REQ", "confidence": n.eprops.get("confidence"),
                               "source": n.eprops.get("source")}
        for c in comps:
            for n in self._nb(c.ref, "IMPLEMENTS_ARCH", "in"):
                if n.ref.label in ("Function", "Class"):
                    impl.setdefault(n.ref.key, {**self._fn(n), "via": f"IMPLEMENTS_ARCH:{c.ref.key}", "confidence": None, "source": "path-glob"})
        tests = {n.ref.key: {"fqn": n.ref.key, "confidence": n.eprops.get("confidence"), "source": n.eprops.get("source")}
                 for n in self._nb(req, "VERIFIES", "in", "TestCase")}
        return {"requirement": node,
                "goals": [n.props for n in self._nb(req, "REFINES")],
                "acceptance_criteria": [n.props for n in self._nb(req, "HAS_CRITERION")],
                "components": [n.props for n in comps],
                "adrs": [a.props for c in comps for a in self._nb(c.ref, "CONSTRAINS", "in")],
                "implementations": list(impl.values()), "tests": list(tests.values())}

    # ---------- blast radius
    def impact(self, fqn: str, depth: int = 3) -> dict:
        fn = Ref("Function", fqn)
        self._need(fn)
        callers = self.s.traverse(fn, "CALLS", "in", depth)
        fn_dist = {fn: 0, **{r: d for r, d in callers.items() if r.label == "Function"}}
        tests = {r.key for r in callers if r.label == "TestCase"}
        reqs: dict[str, dict] = {}
        comps: dict[str, dict] = {}

        def add_req(n, dist, via):
            cur = reqs.get(n.ref.key)
            if cur is None or dist < cur["distance"]:
                reqs[n.ref.key] = {"id": n.ref.key, "title": n.props.get("title"), "status": n.props.get("status"),
                                   "distance": dist, "via": via}

        for f, dist in fn_dist.items():
            tests |= {n.ref.key for n in self._nb(f, "VERIFIES", "in", "TestCase")}
            for n in self._nb(f, "IMPLEMENTS_REQ"):
                add_req(n, dist, f"IMPLEMENTS_REQ:{f.key}")
            for c in self._nb(f, "IMPLEMENTS_ARCH", label="Component"):
                comps.setdefault(c.ref.key, {"id": c.ref.key, "name": c.props.get("name"), "distance": dist})
                for n in self._nb(c.ref, "SATISFIES"):
                    add_req(n, dist, f"component:{c.ref.key}")
        contracts: dict[str, dict] = {}
        for cid in comps:
            for svc in self._service_of(Ref("Component", cid)):
                for ct in self._nb(svc, "EXPOSES"):
                    contracts[ct.ref.key] = {"id": ct.ref.key, "name": ct.props.get("name"), "exposed_by": svc.key,
                                             "consumers": [c.ref.key for c in self._nb(ct.ref, "CONSUMES", "in")]}
        return {"function": fqn, "callers": [{"fqn": r.key, "distance": d} for r, d in sorted(callers.items(), key=lambda x: x[1]) if r.label == "Function"],
                "requirements": sorted(reqs.values(), key=lambda r: (r["distance"], r["id"])),
                "components": sorted(comps.values(), key=lambda c: c["id"]),
                "api_contracts": list(contracts.values()), "tests_to_run": sorted(tests)}

    # ---------- audits
    def drift(self) -> list[dict]:
        found: dict[tuple, dict] = {}
        for f in self.s.nodes("Function"):
            fref = Ref("Function", f["fqn"])
            a_comps = [n.ref for n in self._nb(fref, "IMPLEMENTS_ARCH", label="Component")]
            if not a_comps:
                continue
            for callee in self._nb(fref, "CALLS", label="Function"):
                for a in a_comps:
                    for b in (n.ref for n in self._nb(callee.ref, "IMPLEMENTS_ARCH", label="Component")):
                        if a != b and not self._allowed(a, b):
                            e = found.setdefault((a.key, b.key), {"from_component": a.key, "to_component": b.key, "calls": []})
                            e["calls"].append({"caller": f["fqn"], "callee": callee.ref.key})
        return list(found.values())

    def _allowed(self, a: Ref, b: Ref) -> bool:
        if self.s.has_edge(a, "DEPENDS_ON", b):
            return True
        for sa in self._service_of(a):
            for sb in self._service_of(b):
                if sa != sb and (self.s.has_edge(sa, "DEPENDS_ON", sb) or
                                 any(self.s.has_edge(sa, "CONSUMES", ct.ref) for ct in self._nb(sb, "EXPOSES"))):
                    return True
        return False

    def orphans(self) -> dict:
        reqs = [r for r in self.s.nodes("Requirement")]
        no_tests, no_impl = [], []
        for r in reqs:
            ref = Ref("Requirement", r["id"])
            if not self._nb(ref, "VERIFIES", "in", "TestCase"):
                no_tests.append({"id": r["id"], "title": r["title"], "status": r.get("status")})
            if not self._nb(ref, "IMPLEMENTS_REQ", "in") and not self._nb(ref, "SATISFIES", "in"):
                no_impl.append({"id": r["id"], "title": r["title"], "status": r.get("status")})
        undocumented = []
        for label, key in (("Class", "fqn"), ("Function", "fqn")):
            for n in self.s.nodes(label):
                ref = Ref(label, n[key])
                if not self._nb(ref, "IMPLEMENTS_ARCH") and not self._nb(ref, "IMPLEMENTS_REQ"):
                    undocumented.append({"kind": label, "fqn": n[key], "file": n.get("file")})
        return {"requirements_without_tests": no_tests, "requirements_without_implementation": no_impl,
                "undocumented_code": undocumented,
                "unresolved_requirement_refs": [r["id"] for r in reqs if r.get("status") == "unresolved"]}

    # ---------- GraphRAG
    def _snippet(self, fqn: str, label: str, max_lines: int):
        n = self.s.get(Ref(label, fqn))
        repo = self.s.get(Ref("Repository", n.get("repo", ""))) if n else None
        if not n or not repo:
            return None
        root = Path(repo["root"]).resolve()
        p = (root / n["file"]).resolve()
        if root not in p.parents or not p.is_file():          # never read outside the repository root
            return None
        lines = p.read_text(errors="ignore").splitlines()
        s, e = n.get("start_line", 1), min(n.get("end_line", 1), n.get("start_line", 1) + max_lines - 1)
        return {"fqn": fqn, "file": n["file"], "start_line": s, "end_line": e, "code": "\n".join(lines[s - 1:e])}

    def graphrag_context(self, req_id: str, hops: int = 2, max_snippets: int = 12, max_lines: int = 60) -> dict:
        """Bounded context for an AI agent: requirement + criteria + governing ADRs + component boundaries
        + only the N-hop CALLS neighbourhood around the code that already realises the requirement."""
        tr = self.traceability(req_id)
        comps = [Ref("Component", c["id"]) for c in tr["components"]]
        boundaries = []
        for c in comps:
            svcs = self._service_of(c)
            boundaries.append({"component": c.key, "paths": self.s.get(c).get("paths", []),
                               "depends_on": [n.ref.key for n in self._nb(c, "DEPENDS_ON")],
                               "service": [s.key for s in svcs],
                               "exposes": [ct.ref.key for s in svcs for ct in self._nb(s, "EXPOSES")]})
        cand: dict[Ref, tuple[int, str]] = {}
        for i in tr["implementations"]:
            cand[Ref(i["kind"], i["fqn"])] = (0, i["via"])
        for seed in [r for r, (p, _) in list(cand.items()) if r.label == "Function"]:
            for d in ("out", "in"):
                for r, dist in self.s.traverse(seed, "CALLS", d, hops).items():
                    if r.label == "Function":
                        cand.setdefault(r, (dist, f"CALLS-{d}:{seed.key}"))
        for t in tr["tests"]:
            cand.setdefault(Ref("TestCase", t["fqn"]), (1, "VERIFIES"))
        ordered = sorted(cand.items(), key=lambda kv: (kv[1][0], kv[0].label != "Function", kv[0].key))[:max_snippets]
        snippets = []
        for ref, (dist, why) in ordered:
            sn = self._snippet(ref.key, ref.label, max_lines)
            if sn:
                snippets.append({**sn, "kind": ref.label, "distance": dist, "why": why})
        return {"requirement": tr["requirement"], "goals": tr["goals"], "acceptance_criteria": tr["acceptance_criteria"],
                "adrs": tr["adrs"], "component_boundaries": boundaries, "snippets": snippets,
                "prompt": self._prompt(tr, boundaries, snippets)}

    @staticmethod
    def _prompt(tr, boundaries, snippets) -> str:
        r = tr["requirement"]
        out = [f"# Task: implement/modify code for {r['id']}: {r['title']}", r.get("description", "")]
        if tr["goals"]:
            out.append("Business goals: " + "; ".join(g["title"] for g in tr["goals"]))
        out.append("## Acceptance criteria\n" + "\n".join(f"- {a['text']}" for a in tr["acceptance_criteria"]))
        if tr["adrs"]:
            out.append("## Architecture constraints (must follow)\n" + "\n".join(f"- {a['id']}: {a['title']} {a.get('decision', '')}" for a in tr["adrs"]))
        out.append("## Component boundaries (do not add dependencies outside these)\n" + "\n".join(
            f"- {b['component']} paths={b['paths']} may depend on {b['depends_on']}" for b in boundaries))
        out.append("## Relevant code")
        out += [f"### {s['fqn']} ({s['file']}:{s['start_line']}-{s['end_line']}, {s['why']})\n```python\n{s['code']}\n```" for s in snippets]
        return "\n\n".join(out)

"""GraphRAG for free-text questions:  query -> seed nodes (search) -> graph traversal -> ranked, explained files.

1. SEARCH   TF-IDF index over node text (requirements, criteria, components, ADRs, functions, classes, tests, files,
            tables, commits). Exact ids in the question (REQ-104, ADR-008) become certain seeds.
2. TRAVERSE each seed is walked to files along typed edges (IMPLEMENTS_REQ, SATISFIES, IMPLEMENTS_ARCH, CONSTRAINS, VERIFIES,
            DEFINES, READS/WRITES, CHANGED_IN) plus CALLS neighbours; each hop has a weight.
3. RANK     evidence is capped per (file, seed) and combined across seeds with noisy-OR, so files supported by several
            independent paths rank higher. Every answer carries the evidence, so retrieval can be audited.
4. ANSWER   deterministic summary by default; optional LLM summary that may only mention retrieved files."""
from __future__ import annotations
import json, math, re
from collections import Counter, defaultdict
from dataclasses import dataclass
from .ontology import NODE_TYPES
from .store.base import GraphStore, Ref

STOP = set("""a an the and or of to in on for with by from at as is are was were be been it its this that these those which what
where when who whom how do does did can could should would will shall i we you they he she them our your their my me us not no yes
if then than so such into about over under up down out any all each some more most other file files code function functions method
class module implement implemented implementation implements used use using need needs want find show give tell please src py md yaml
yml txt applicable relevant""".split())
ID_RE = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")


def stem(w: str) -> str:
    if len(w) > 4 and (w.endswith("ies") or w.endswith("ied")):
        w = w[:-3] + "y"
    elif len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif len(w) > 4 and w.endswith(("sses", "xes", "zes", "ches", "shes")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w[:8]


def tokens(text: str) -> list[str]:
    text = ID_RE.sub(" ", text)                                 # ticket ids carry no semantics; the graph links them explicitly
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [stem(w.lower()) for w in re.findall(r"[A-Za-z]+", text) if len(w) > 1 and w.lower() not in STOP]


class TfidfIndex:
    """Small inverted-index TF-IDF (cosine). Swap in a dense/vector index by providing the same `query` method."""

    def __init__(self, docs: dict):
        toks = {k: tokens(t) for k, t in docs.items()}
        df: Counter = Counter()
        for ts in toks.values():
            df.update(set(ts))
        n = len(docs)
        self.idf = {t: math.log((n + 1) / (c + 0.5)) + 1 for t, c in df.items()}
        self.post: dict = defaultdict(list)
        for k, ts in toks.items():
            w = {t: (1 + math.log(c)) * self.idf[t] for t, c in Counter(ts).items()}
            norm = math.sqrt(sum(x * x for x in w.values())) or 1.0
            for t, x in w.items():
                self.post[t].append((k, x / norm))

    def query(self, text: str, k: int = 12) -> list[tuple]:
        """-> [(key, cosine, coverage)]; coverage = share of the query's idf mass that the document contains."""
        qw = {t: (1 + math.log(c)) * self.idf[t] for t, c in Counter(tokens(text)).items() if t in self.idf}
        qn = math.sqrt(sum(x * x for x in qw.values()))
        if not qn:
            return []
        total = sum(self.idf[t] for t in qw)
        sc: dict = defaultdict(float)
        cov: dict = defaultdict(float)
        for t, x in qw.items():
            for key, w in self.post[t]:
                sc[key] += (x / qn) * w
                cov[key] += self.idf[t]
        return sorted(((key, v, cov[key] / total) for key, v in sc.items()), key=lambda r: (-r[1], r[0]))[:k]


@dataclass
class Evidence:
    file: str
    strength: float
    role: str                 # implementation | test | related | change | doc
    via: str
    seed: tuple
    symbol: str | None = None


def _is_test_path(p: str) -> bool:
    parts = p.split("/")
    return "tests" in parts[:-1] or parts[-1].startswith("test_") or parts[-1].endswith("_test.py")


class RagService:
    def __init__(self, store: GraphStore, min_seed_score: float = 0.1, seed_saturation: float = 0.6):
        self.s, self.min_seed, self.sat = store, min_seed_score, seed_saturation
        self._sig = None
        self._index: TfidfIndex | None = None

    # ------------------------------------------------------------ indexing
    def _signature(self) -> str:
        return json.dumps(self.s.stats(), sort_keys=True)

    def _build(self) -> TfidfIndex:
        docs: dict = {}
        key = lambda label, n: (label, n[NODE_TYPES[label].key])
        for r in self.s.nodes("Requirement"):
            if r.get("status") == "unresolved":
                continue
            crit = [n.props["text"] for n in self.s.neighbors(Ref("Requirement", r["id"]), "HAS_CRITERION")]
            docs[key("Requirement", r)] = " ".join([r["title"], r["title"], r.get("description", ""), *crit])
        for a in self.s.nodes("AcceptanceCriterion"):
            docs[key("AcceptanceCriterion", a)] = a["text"]
        for c in self.s.nodes("Component"):
            docs[key("Component", c)] = f"{c['name']} {c['name']} {c.get('description', '')}"
        for a in self.s.nodes("ADR"):
            docs[key("ADR", a)] = f"{a['title']} {a['title']} {a.get('decision', '')}"
        for label in ("Function", "Class", "TestCase"):
            for n in self.s.nodes(label):
                docs[key(label, n)] = f"{n['name']} {n['name']} {n.get('summary', '')}"
        for f in self.s.nodes("File"):
            if f.get("exists") is not False:
                docs[key("File", f)] = f"{f['path']} {f['path']} {f.get('module', '')}"
        for t in self.s.nodes("DatabaseTable"):
            docs[key("DatabaseTable", t)] = f"{t['name']} {t['name']} table {t.get('model', '')}"
        for c in self.s.nodes("Commit"):
            docs[key("Commit", c)] = c.get("message", "")
        return TfidfIndex(docs)

    def index(self) -> TfidfIndex:
        sig = self._signature()
        if sig != self._sig:                                   # rebuilt automatically after every ingest
            self._index, self._sig = self._build(), sig
        return self._index

    # ------------------------------------------------------------ traversal
    def _nb(self, ref, rel, d="out", label=None):
        return [n for n in self.s.neighbors(ref, rel, d) if label is None or n.ref.label == label]

    def _file_of(self, ref: Ref) -> str | None:
        n = self.s.get(ref)
        f = n.get("file") if n else None
        return f if f and (self.s.get(Ref("File", f)) or {}).get("exists") is not False else None

    def _has_symbols(self, path: str) -> bool:
        return bool(self._nb(Ref("File", path), "DEFINES", "out"))

    def _comp_files(self, comp: Ref, factor: float, via: str, seed, out):
        for f in self._nb(comp, "IMPLEMENTS_ARCH", "in", "File"):
            if f.props.get("exists") is not False:
                w = 0.8 if self._has_symbols(f.ref.key) else 0.8 * 0.3      # empty modules (e.g. __init__.py) are weak evidence
                out.append(Evidence(f.ref.key, w * factor, "implementation", f"{via} -> component {comp.key}", seed))

    def _req_files(self, req: Ref, factor: float, via: str, seed, out):
        for n in self._nb(req, "IMPLEMENTS_REQ", "in"):
            f = self._file_of(n.ref)
            if f:
                out.append(Evidence(f, 0.9 * factor, "implementation", f"{via} -> implemented by {n.ref.key}", seed, n.ref.key))
        for c in self._nb(req, "SATISFIES", "in", "Component"):
            self._comp_files(c.ref, 0.7 / 0.8 * factor, f"{via} -> satisfied by", seed, out)
        for t in self._nb(req, "VERIFIES", "in", "TestCase"):
            f = self._file_of(t.ref)
            if f:
                out.append(Evidence(f, 0.5 * factor, "test", f"{via} -> verified by {t.ref.key}", seed, t.ref.key))

    def _expand(self, seed: tuple, strength: float, text: str, hops: int) -> list[Evidence]:
        label, key = seed
        ref, out = Ref(label, key), []
        what = f"{label} {key}"
        if label in ("Function", "Class"):
            f = self._file_of(ref)
            if f:
                out.append(Evidence(f, strength * (1.0 if label == "Function" else 0.9), "implementation", f"{what} matches the question", seed, key))
            if label == "Function" and hops:
                for d in ("out", "in"):
                    for r, dist in self.s.traverse(ref, "CALLS", d, hops).items():
                        if r.label == "Function" and (ff := self._file_of(r)):
                            out.append(Evidence(ff, strength * 0.35 ** dist, "related",
                                                f"{what} {'calls' if d == 'out' else 'is called by'} {r.key}", seed, r.key))
        elif label == "TestCase":
            f = self._file_of(ref)
            if f:
                out.append(Evidence(f, strength * 0.8, "test", f"{what} matches the question", seed, key))
            for n in self._nb(ref, "CALLS", label="Function"):
                if ff := self._file_of(n.ref):
                    out.append(Evidence(ff, strength * 0.5, "implementation", f"{what} exercises {n.ref.key}", seed, n.ref.key))
        elif label == "File":
            role = "test" if _is_test_path(key) else "implementation" if key.endswith(".py") else "doc"
            w = 0.9 if role != "doc" else 0.5                    # a name match on docs/config is weak evidence
            out.append(Evidence(key, strength * w, role, "file path matches the question", seed))
        elif label == "DatabaseTable":
            for f in self._nb(ref, "DEFINES", "in", "File"):
                out.append(Evidence(f.ref.key, strength * 0.9, "implementation", f"defines table {key}", seed))
            for rel in ("READS", "WRITES"):
                for n in self._nb(ref, rel, "in", "Function"):
                    if ff := self._file_of(n.ref):
                        out.append(Evidence(ff, strength * 0.5, "related", f"{n.ref.key} {rel.lower()} table {key}", seed, n.ref.key))
        elif label == "Requirement":
            self._req_files(ref, strength, f"requirement {key}", seed, out)
        elif label == "AcceptanceCriterion":
            for r in self._nb(ref, "HAS_CRITERION", "in", "Requirement"):
                self._req_files(r.ref, strength * 0.9, f"criterion of {r.ref.key}", seed, out)
        elif label == "Component":
            self._comp_files(ref, strength, f"component {key}", seed, out)
        elif label == "ADR":
            for t in self._nb(ref, "CONSTRAINS"):
                if t.ref.label == "Component":
                    self._comp_files(t.ref, strength * 0.5 / 0.8, f"ADR {key} constrains", seed, out)
                else:
                    for c in self._nb(t.ref, "CONTAINS", "out", "Component"):
                        self._comp_files(c.ref, strength * 0.4 / 0.8, f"ADR {key} constrains service {t.ref.key}", seed, out)
        elif label == "Commit":
            short = (self.s.get(ref) or {}).get("short", key[:8])
            for f in self._nb(ref, "CHANGED_IN", "in", "File"):
                if f.props.get("exists") is not False:
                    out.append(Evidence(f.ref.key, strength * 0.6, "change", f"commit {short} \"{(self.s.get(ref) or {}).get('message', '')[:60]}\"", seed))
        return out

    # ------------------------------------------------------------ query
    def query(self, question: str, top_files: int = 5, seeds: int = 12, hops: int = 1, include_tests: bool = True,
              min_score: float = 0.3, llm=None) -> dict:
        idx = self.index()
        hits = [(k, c, cv) for k, c, cv in idx.query(question, seeds) if c >= self.min_seed]
        seed_map = {k: min(1.0, c / self.sat) * cv ** 0.7 for k, c, cv in hits}
        for rid in ID_RE.findall(question):                            # explicit ids are certain seeds
            for label in ("Requirement", "ADR"):
                if self.s.get(Ref(label, rid)) is not None:
                    seed_map[(label, rid)] = 1.0
        ev: list[Evidence] = []
        for seed, st in seed_map.items():
            ev += self._expand(seed, st, question, hops)
        per: dict[str, dict[tuple, Evidence]] = defaultdict(dict)       # best evidence per (file, seed)
        for e in ev:
            cur = per[e.file].get(e.seed)
            if cur is None or e.strength > cur.strength:
                per[e.file][e.seed] = e
        files = []
        for path, by_seed in per.items():
            es = sorted(by_seed.values(), key=lambda e: -e.strength)
            top, miss = min(es[0].strength, 0.99), 1.0
            for e in es[1:]:
                miss *= 1 - min(e.strength, 0.99)
            score = top + (1 - top) * 0.35 * (1 - miss)
            roles = {e.role for e in es if e.strength >= 0.3}
            role = ("implementation" if "implementation" in roles else "test" if roles == {"test"} else
                    "change" if "change" in roles and len(roles) == 1 else "doc" if roles == {"doc"} else "related")
            if _is_test_path(path) and role != "implementation":
                role = "test"
            if role == "test" and not include_tests:
                continue
            node = self.s.get(Ref("File", path)) or {}
            files.append({"path": path, "score": round(score, 3), "role": role,
                          "symbols": sorted({e.symbol for e in es if e.symbol})[:8],
                          "reasons": [f"{e.via} (strength {e.strength:.2f})" for e in es[:3]],
                          "requirements": sorted({e.seed[1] for e in es if e.seed[0] == "Requirement"} |
                                                 {r.ref.key for fq in {e.symbol for e in es if e.symbol and e.role == "implementation"}
                                                  for r in self._nb(Ref("Function", fq), "IMPLEMENTS_REQ")}),
                          "components": [c.ref.key for c in self._nb(Ref("File", path), "IMPLEMENTS_ARCH", label="Component")],
                          "last_commit_at": node.get("last_commit_at"), "last_author": node.get("last_author"),
                          "commit_count": node.get("commit_count")})
        files = sorted((f for f in files if f["score"] >= min_score), key=lambda f: (-f["score"], f["path"]))[:top_files]
        ctx = self._context(seed_map, hits)
        res = {"query": question, "files": files,
               "trace": {"seeds": [{"type": k[0], "id": k[1], "strength": round(v, 3)} for k, v in
                                   sorted(seed_map.items(), key=lambda kv: -kv[1])[:seeds]],
                         "evidence_paths": len(ev), "hops": hops},
               "context": ctx}
        res["answer"] = self._answer(res)
        res["llm_used"] = False
        if llm is not None and files:
            self._synthesize(llm, res)
        return res

    def _context(self, seed_map, hits) -> dict:
        out: dict = {"requirements": [], "components": [], "adrs": []}
        for (label, key), st in sorted(seed_map.items(), key=lambda kv: -kv[1]):
            ref = Ref(label, key)
            if label in ("Requirement", "AcceptanceCriterion") and len(out["requirements"]) < 3:
                rid = key if label == "Requirement" else (self._nb(ref, "HAS_CRITERION", "in", "Requirement") or [None])[0]
                rid = rid if isinstance(rid, str) else (rid.ref.key if rid else None)
                if rid and all(r["id"] != rid for r in out["requirements"]):
                    r = self.s.get(Ref("Requirement", rid)) or {}
                    impl = bool(self._nb(Ref("Requirement", rid), "IMPLEMENTS_REQ", "in") or self._nb(Ref("Requirement", rid), "SATISFIES", "in"))
                    out["requirements"].append({"id": rid, "title": r.get("title"), "status": r.get("status"), "has_implementation": impl})
            elif label == "Component" and len(out["components"]) < 3:
                out["components"].append({"id": key, "name": (self.s.get(ref) or {}).get("name")})
            elif label == "ADR" and len(out["adrs"]) < 3:
                out["adrs"].append({"id": key, "title": (self.s.get(ref) or {}).get("title")})
        return out

    @staticmethod
    def _answer(res: dict) -> str:
        f = res["files"]
        unimpl = [r for r in res["context"]["requirements"] if not r["has_implementation"]]
        if not f:
            msg = "No file in the graph is confidently applicable to this question."
            if unimpl:
                msg += " Matching requirement(s) with no implementation yet: " + ", ".join(f"{r['id']} ({r['title']})" for r in unimpl) + "."
            return msg
        top = f[0]
        s = f"Most applicable: {top['path']} (confidence {top['score']:.2f}, {top['role']}). Why: {top['reasons'][0]}."
        if len(f) > 1:
            s += " Also relevant: " + "; ".join(f"{x['path']} ({x['score']:.2f}, {x['role']})" for x in f[1:4]) + "."
        return s

    @staticmethod
    def _synthesize(llm, res: dict) -> None:
        cands = [{k: f[k] for k in ("path", "score", "role", "symbols", "reasons", "requirements", "last_commit_at")} for f in res["files"]]
        system = ("You help developers find which source files apply to their question. Use ONLY the candidate files and context given. "
                  'Respond with JSON: {"answer": str (2-4 sentences, cite file paths and why), "files": [paths ordered by relevance], '
                  '"confidence": "high"|"medium"|"low"}. Never mention a file that is not in candidates.')
        try:
            out = llm.json(system, json.dumps({"question": res["query"], "candidates": cands, "context": res["context"]}))
        except Exception as e:                                   # never lose the deterministic answer
            res["llm_error"] = f"{type(e).__name__}: {e}"
            return
        allowed = {f["path"] for f in res["files"]}
        ordered = [p for p in out.get("files", []) if p in allowed]
        res["llm_dropped_unknown_files"] = [p for p in out.get("files", []) if p not in allowed]
        if ordered:
            by = {f["path"]: f for f in res["files"]}
            res["files"] = [by[p] for p in ordered] + [f for f in res["files"] if f["path"] not in ordered]
        if isinstance(out.get("answer"), str) and out["answer"].strip():
            res["answer"], res["llm_used"] = out["answer"].strip(), True
            res["llm_confidence"] = out.get("confidence")

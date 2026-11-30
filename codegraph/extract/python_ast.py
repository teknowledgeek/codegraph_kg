"""Deterministic AST extraction (stdlib `ast`): File/Class/Function/TestCase nodes, CALLS, READS/WRITES,
complexity, line numbers, commit hash, and explicit `Implements REQ-1` / `Verifies REQ-1` markers."""
from __future__ import annotations
import ast, re, subprocess
from dataclasses import dataclass, field
from pathlib import Path
from ..store.base import GraphStore, Ref

IGNORE_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", "build", "dist", ".mypy_cache"}
MARKER = re.compile(r"\b(implements|verifies)\b[:\s]+((?:[A-Z][A-Z0-9]*-\d+)(?:\s*(?:,|and|&)\s*[A-Z][A-Z0-9]*-\d+)*)", re.I)
REQ_ID = re.compile(r"[A-Z][A-Z0-9]*-\d+")


@dataclass
class Marker:
    kind: str          # implements | verifies
    ref: Ref
    req_id: str


@dataclass
class FuncInfo:
    fqn: str
    node: ast.AST
    file: "FileInfo"
    cls: str | None
    is_test: bool


@dataclass
class FileInfo:
    path: str
    module: str
    src: str
    tree: ast.Module
    is_test: bool
    imports: dict = field(default_factory=dict)       # local name -> fqn
    funcs: dict = field(default_factory=dict)         # local name -> fqn (top-level, non-test)
    classes: dict = field(default_factory=dict)       # local name -> fqn

    def local(self, name: str):
        return self.funcs.get(name) or self.classes.get(name) or self.imports.get(name)


@dataclass
class ExtractResult:
    files: int = 0
    classes: int = 0
    functions: int = 0
    tests: int = 0
    calls: int = 0
    tables: int = 0
    markers: list = field(default_factory=list)
    errors: list = field(default_factory=list)


def commit_hash(root: Path):
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None if out.returncode == 0 else None
    except Exception:
        return None


def module_name(rel: str, source_roots) -> str:
    parts = rel[:-3].split("/")
    if parts and parts[0] in source_roots:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def complexity(node: ast.AST) -> int:
    c = 1
    for n in ast.walk(node):
        if isinstance(n, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)):
            c += 1
        elif isinstance(n, ast.BoolOp):
            c += len(n.values) - 1
        elif isinstance(n, ast.comprehension):
            c += 1 + len(n.ifs)
    return c


def signature(node) -> str:
    a = node.args
    names = [x.arg for x in a.posonlyargs + a.args] + (["*" + a.vararg.arg] if a.vararg else []) \
        + [x.arg for x in a.kwonlyargs] + (["**" + a.kwarg.arg] if a.kwarg else [])
    return f"{node.name}({', '.join(names)})"


def _markers(text: str):
    for m in MARKER.finditer(text):
        for rid in REQ_ID.findall(m.group(2)):
            yield m.group(1).lower(), rid


def _is_test_file(rel: str) -> bool:
    p = rel.split("/")
    return "tests" in p[:-1] or "test" in p[:-1] or p[-1].startswith("test_") or p[-1].endswith("_test.py")


def _imports(tree) -> dict:
    out = {}
    for n in tree.body:
        if isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            for a in n.names:
                out[a.asname or a.name] = f"{n.module}.{a.name}"
        elif isinstance(n, ast.Import):
            for a in n.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
    return out


def extract_python(store: GraphStore, root, repo_name: str, source_roots=("src",)) -> ExtractResult:
    root, res = Path(root).resolve(), ExtractResult()
    repo = store.upsert_node("Repository", {"name": repo_name, "root": str(root), "commit": commit_hash(root)})
    files: list[FileInfo] = []
    for p in sorted(root.rglob("*.py")):
        if any(x in IGNORE_DIRS for x in p.relative_to(root).parts):
            continue
        rel = p.relative_to(root).as_posix()
        try:
            src = p.read_text(encoding="utf-8")
            files.append(FileInfo(rel, module_name(rel, source_roots), src, ast.parse(src), _is_test_file(rel)))
        except (SyntaxError, UnicodeDecodeError) as e:
            res.errors.append(f"{rel}: {e}")

    funcs: dict[str, FuncInfo] = {}      # non-test functions/methods
    tests: dict[str, FuncInfo] = {}
    classes: dict[str, str] = {}         # fqn -> file path
    models: dict[str, str] = {}          # class fqn -> table name
    by_name: dict[str, list[str]] = {}
    cls_marks: list[tuple[str, str, ast.ClassDef, FileInfo]] = []

    # ---- pass 1: definitions
    for fi in files:
        fi.imports = _imports(fi.tree)
        fref = store.upsert_node("File", {"path": fi.path, "repo": repo_name, "module": fi.module,
                                          "loc": len(fi.src.splitlines())})
        store.upsert_edge(repo, "CONTAINS", fref)
        res.files += 1
        for n in fi.tree.body:
            if isinstance(n, ast.ClassDef) and not fi.is_test:
                cfqn = f"{fi.module}.{n.name}"
                fi.classes[n.name], classes[cfqn] = cfqn, fi.path
                doc = ast.get_docstring(n) or ""
                cref = store.upsert_node("Class", {"fqn": cfqn, "name": n.name, "file": fi.path, "repo": repo_name,
                                                   "start_line": n.lineno, "end_line": n.end_lineno,
                                                   "docstring": doc[:300], "summary": f"{cfqn} {doc[:300]}"})
                store.upsert_edge(fref, "DEFINES", cref)
                res.classes += 1
                for k, rid in _markers(doc):
                    if k == "implements":
                        res.markers.append(Marker(k, cref, rid))
                for b in n.body:
                    if isinstance(b, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in b.targets) \
                            and isinstance(b.value, ast.Constant) and isinstance(b.value.value, str):
                        models[cfqn] = b.value.value
                        t = store.upsert_node("DatabaseTable", {"name": b.value.value, "repo": repo_name, "model": cfqn})
                        store.upsert_edge(fref, "DEFINES", t)
                        res.tables += 1
                    if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _register(store, res, fi, fref, b, cfqn, cref, funcs, tests, by_name, repo_name)
            elif isinstance(n, ast.ClassDef) and fi.is_test:
                for b in n.body:
                    if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) and b.name.startswith("test"):
                        _register(store, res, fi, fref, b, f"{fi.module}.{n.name}", None, funcs, tests, by_name, repo_name)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not fi.is_test or n.name.startswith("test"):
                    _register(store, res, fi, fref, n, None, None, funcs, tests, by_name, repo_name)

    # ---- pass 2: call graph + data access
    model_names = set(models)
    for fn in list(funcs.values()) + list(tests.values()):
        src_ref = Ref("TestCase" if fn.is_test else "Function", fn.fqn)
        call_name_ids = {id(c.func) for c in ast.walk(fn.node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        for c in (x for x in ast.walk(fn.node) if isinstance(x, ast.Call)):
            for target, how in _resolve_call(c, fn, funcs, classes, by_name):
                if target != fn.fqn:
                    store.upsert_edge(src_ref, "CALLS", Ref("Function", target),
                                      {"resolution": how, "confidence": 1.0 if how == "exact" else 0.5})
                    res.calls += 1
        if fn.is_test:
            continue
        for nm in (x for x in ast.walk(fn.node) if isinstance(x, ast.Name)):
            t = fn.file.local(nm.id)
            if t in model_names:
                rel = "WRITES" if id(nm) in call_name_ids else "READS"
                store.upsert_edge(src_ref, rel, Ref("DatabaseTable", models[t]), {"source": "heuristic"})
    return res


def _register(store, res, fi, fref, node, cls_fqn, cref, funcs, tests, by_name, repo_name):
    is_test = fi.is_test
    fqn = f"{cls_fqn or fi.module}.{node.name}"
    seg = ast.get_source_segment(fi.src, node) or ""
    lines = fi.src.splitlines()
    above = "\n".join(lines[max(0, node.lineno - 3):node.lineno - 1])
    doc = ast.get_docstring(node) or ""
    props = {"fqn": fqn, "name": node.name, "file": fi.path, "repo": repo_name, "start_line": node.lineno,
             "end_line": node.end_lineno, "complexity": complexity(node), "signature": signature(node),
             "docstring": doc[:300], "summary": f"{fqn} {signature(node)} {doc[:300]}"}
    label = "TestCase" if is_test else "Function"
    ref = store.upsert_node(label, props)
    store.upsert_edge(cref or fref, "DEFINES", ref) if not is_test else store.upsert_edge(fref, "DEFINES", ref)
    info = FuncInfo(fqn, node, fi, cls_fqn, is_test)
    if is_test:
        tests[fqn] = info
        res.tests += 1
    else:
        funcs[fqn] = info
        by_name.setdefault(node.name, []).append(fqn)
        if cls_fqn is None:
            fi.funcs[node.name] = fqn
        res.functions += 1
    for k, rid in _markers(seg + "\n" + above):
        if (k == "implements" and not is_test) or (k == "verifies" and is_test):
            res.markers.append(Marker(k, ref, rid))


def _targets(t, how, funcs, classes):
    if t is None:
        return []
    if t in funcs:
        return [(t, how)]
    if t in classes and f"{t}.__init__" in funcs:
        return [(f"{t}.__init__", how)]
    return []


def _resolve_call(call, fn: FuncInfo, funcs, classes, by_name):
    f, fi = call.func, fn.file
    if isinstance(f, ast.Name):
        return _targets(fi.local(f.id), "exact", funcs, classes)
    if isinstance(f, ast.Attribute):
        if isinstance(f.value, ast.Name):
            if f.value.id in ("self", "cls") and fn.cls and f"{fn.cls}.{f.attr}" in funcs:
                return [(f"{fn.cls}.{f.attr}", "exact")]
            mod = fi.imports.get(f.value.id)
            if mod:
                r = _targets(f"{mod}.{f.attr}", "exact", funcs, classes)
                if r:
                    return r
        cands = by_name.get(f.attr, [])
        if len(cands) == 1:
            return [(cands[0], "heuristic")]
    return []

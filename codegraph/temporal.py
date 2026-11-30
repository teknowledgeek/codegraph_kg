"""Time-aware queries over the Commit / File graph (backend-agnostic; Cypher equivalents in cypher/queries.cypher)."""
from __future__ import annotations
from collections import Counter, defaultdict
from datetime import datetime, timezone
from .queries import GraphService
from .store.base import GraphStore, NodeNotFound, Ref


def to_epoch(value: str | int | float | None, default: int | None = None) -> int | None:
    """ISO 8601 ('2026-03-01', '2026-03-01T10:00:00+05:30', '...Z') or epoch seconds -> epoch seconds (UTC)."""
    if value in (None, ""):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())


class TemporalService:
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

    def _lineage(self, path: str) -> list[str]:
        out, cur = [path], path
        while True:
            prev = self._nb(Ref("File", cur), "RENAMED_FROM")
            if not prev or prev[0].ref.key in out:
                return out
            cur = prev[0].ref.key
            out.append(cur)

    def _file_functions(self, path: str) -> list[Ref]:
        f = Ref("File", path)
        fns = [n.ref for n in self._nb(f, "DEFINES", label="Function")]
        for c in self._nb(f, "DEFINES", label="Class"):
            fns += [n.ref for n in self._nb(c.ref, "DEFINES", label="Function")]
        return fns

    def _commit_summary(self, c: dict) -> dict:
        return {"sha": c["sha"], "short": c.get("short", c["sha"][:8]), "committed_at": c.get("committed_at"), "ts": c["ts"],
                "author": c.get("author"), "message": c.get("message"),
                "requirements": [n.ref.key for n in self._nb(Ref("Commit", c["sha"]), "REFERENCES")]}

    # ---------- per-file history
    def file_history(self, path: str, limit: int = 50, follow_renames: bool = True) -> dict:
        self._need(Ref("File", path))
        paths = self._lineage(path) if follow_renames else [path]
        rows = []
        for p in paths:
            for n in self._nb(Ref("File", p), "CHANGED_IN"):
                if n.eprops.get("renamed_to") in paths:        # the rename is already shown on the new name's entry
                    continue
                rows.append({**self._commit_summary(n.props), "path_at_commit": p, "change_type": n.eprops.get("change_type"),
                             "additions": n.eprops.get("additions"), "deletions": n.eprops.get("deletions"),
                             "renamed_to": n.eprops.get("renamed_to")})
        rows.sort(key=lambda r: (r["ts"], r["path_at_commit"] == path), reverse=True)
        node = self.s.get(Ref("File", path))
        return {"path": path, "exists": node.get("exists", True), "lineage": paths, "commit_count": len(rows),
                "first_commit_at": rows[-1]["committed_at"] if rows else None,
                "last_commit_at": rows[0]["committed_at"] if rows else None, "history": rows[:limit]}

    def file_as_of(self, path: str, at: str | int) -> dict:
        """Which commit defined this file's state at time `at`, and did it exist then?"""
        t = to_epoch(at)
        hist = [r for r in self.file_history(path, limit=10**9)["history"] if r["ts"] <= t]
        if not hist:
            return {"path": path, "as_of": at, "existed": False, "version": None}
        v = hist[0]
        return {"path": path, "as_of": at, "existed": not v["change_type"].startswith("D"), "version": v}

    # ---------- commits and windows
    def commit(self, sha: str) -> dict:
        ref = Ref("Commit", sha)
        node = self.s.get(ref)
        if node is None:                                   # allow abbreviated shas
            m = [c for c in self.s.nodes("Commit") if c["sha"].startswith(sha)]
            if len(m) > 1:
                raise ValueError(f"Ambiguous sha prefix '{sha}' ({len(m)} matches)")
            if not m:
                raise NodeNotFound(f"Commit '{sha}' not found")
            node, ref = m[0], Ref("Commit", m[0]["sha"])
        files = [{"path": n.ref.key, "change_type": n.eprops.get("change_type"), "additions": n.eprops.get("additions"),
                  "deletions": n.eprops.get("deletions"), "old_path": n.eprops.get("old_path")}
                 for n in self._nb(ref, "CHANGED_IN", "in")]
        return {"commit": node, "parents": [n.ref.key for n in self._nb(ref, "HAS_PARENT")],
                "files": sorted(files, key=lambda f: f["path"]), "requirements": [n.ref.key for n in self._nb(ref, "REFERENCES")]}

    def changes(self, since=None, until=None, path_prefix: str | None = None, limit: int = 200) -> dict:
        """Everything that changed in a time window, and which requirements that touches."""
        lo, hi = to_epoch(since, 0), to_epoch(until, 2**62)
        commits = sorted((c for c in self.s.nodes("Commit") if lo <= c["ts"] <= hi), key=lambda c: -c["ts"])
        files: dict[str, dict] = {}
        out = []
        for c in commits:
            cfiles = [n for n in self._nb(Ref("Commit", c["sha"]), "CHANGED_IN", "in")
                      if not path_prefix or n.ref.key.startswith(path_prefix)]
            if path_prefix and not cfiles:
                continue
            for n in cfiles:
                f = files.setdefault(n.ref.key, {"path": n.ref.key, "commits": 0, "additions": 0, "deletions": 0, "last_change_ts": 0})
                f["commits"] += 1
                f["additions"] += n.eprops.get("additions") or 0
                f["deletions"] += n.eprops.get("deletions") or 0
                f["last_change_ts"] = max(f["last_change_ts"], c["ts"])
            out.append({**self._commit_summary(c), "files": len(cfiles)})
        reqs: dict[str, dict] = {}

        def add(rid, via):
            n = self.s.get(Ref("Requirement", rid)) or {}
            reqs.setdefault(rid, {"id": rid, "title": n.get("title"), "via": set()})["via"].add(via)

        for o in out:
            for rid in o["requirements"]:
                add(rid, "commit-message")
        for path in files:
            if (self.s.get(Ref("File", path)) or {}).get("exists") is False:
                continue
            for fn in self._file_functions(path):          # file-level approximation: any function in a changed file
                for r in self._nb(fn, "IMPLEMENTS_REQ"):
                    add(r.ref.key, f"code:{path}")
            for comp in self._nb(Ref("File", path), "IMPLEMENTS_ARCH", label="Component"):
                for r in self._nb(comp.ref, "SATISFIES"):
                    add(r.ref.key, f"component:{comp.ref.key}")
        return {"window": {"since": since, "until": until, "path_prefix": path_prefix}, "commit_count": len(out),
                "commits": out[:limit], "files": sorted(files.values(), key=lambda f: -f["commits"]),
                "requirements_affected": sorted(({**r, "via": sorted(r["via"])} for r in reqs.values()), key=lambda r: r["id"])}

    # ---------- analytics
    def hotspots(self, top: int = 10, since=None) -> list[dict]:
        """Files that change often AND are complex. score = commits * max(1, total function complexity)."""
        lo = to_epoch(since, 0)
        rows = []
        for f in self.s.nodes("File"):
            if f.get("exists") is False:
                continue
            ed = [n.eprops for n in self._nb(Ref("File", f["path"]), "CHANGED_IN") if n.eprops.get("ts", 0) >= lo]
            if not ed:
                continue
            cx = sum((self.s.get(r) or {}).get("complexity", 0) for r in self._file_functions(f["path"]))
            rows.append({"path": f["path"], "commits": len(ed), "churn": sum((e.get("additions") or 0) + (e.get("deletions") or 0) for e in ed),
                         "complexity": cx, "score": len(ed) * max(1, cx), "last_commit_at": f.get("last_commit_at")})
        return sorted(rows, key=lambda r: (-r["score"], r["path"]))[:top]

    def cochange(self, path: str, min_support: int = 2, top: int = 10) -> dict:
        """Files that repeatedly change in the same commits as `path` (hidden coupling)."""
        self._need(Ref("File", path))
        mine = self._nb(Ref("File", path), "CHANGED_IN")
        cnt: Counter = Counter()
        for n in mine:
            for other in self._nb(n.ref, "CHANGED_IN", "in"):
                if other.ref.key != path:
                    cnt[other.ref.key] += 1
        total = len(mine)
        return {"path": path, "commits": total,
                "coupled": [{"path": p, "support": c, "confidence": round(c / total, 2)}
                            for p, c in cnt.most_common() if c >= min_support][:top]}

    def requirement_timeline(self, req_id: str) -> dict:
        req = Ref("Requirement", req_id)
        self._need(req)
        commits = sorted((n.props for n in self._nb(req, "REFERENCES", "in")), key=lambda c: c["ts"])
        files: dict[str, int] = defaultdict(int)
        for c in commits:
            for n in self._nb(Ref("Commit", c["sha"]), "CHANGED_IN", "in"):
                files[n.ref.key] += 1
        tr = GraphService(self.s).traceability(req_id)
        impl_files = {i["file"] for i in tr["implementations"] if i.get("file")}
        test_files = {(self.s.get(Ref("TestCase", t["fqn"])) or {}).get("file") for t in tr["tests"]} - {None}
        stale = []
        for i in impl_files:
            it = (self.s.get(Ref("File", i)) or {}).get("last_commit_ts")
            for t in test_files:
                tn = self.s.get(Ref("File", t)) or {}
                if it is not None and tn.get("last_commit_ts") is not None and it > tn["last_commit_ts"]:
                    stale.append({"test_file": t, "test_last_changed": tn.get("last_commit_at"), "code_file": i,
                                  "code_last_changed": (self.s.get(Ref("File", i)) or {}).get("last_commit_at")})
        return {"requirement": req_id, "commit_count": len(commits),
                "first_commit_at": commits[0].get("committed_at") if commits else None,
                "last_commit_at": commits[-1].get("committed_at") if commits else None,
                "commits": [self._commit_summary(c) for c in reversed(commits)],
                "files_touched": [{"path": p, "commits": n} for p, n in sorted(files.items(), key=lambda x: -x[1])],
                "tests_older_than_code": stale}

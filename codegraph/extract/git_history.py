"""Temporal layer: one Commit node per git commit (with timestamps) and, for every file a commit touched,
(File)-[:CHANGED_IN {ts, committed_at, change_type, additions, deletions}]->(Commit).
Also: (Commit)-[:HAS_PARENT]->(Commit), (Commit)-[:REFERENCES]->(Requirement) from ticket ids in messages,
(File)-[:RENAMED_FROM]->(File), and per-file summary properties (first/last commit time, commit_count, last author).
Re-runs are incremental: only commits after Repository.history_head are read."""
from __future__ import annotations
import re, subprocess
from dataclasses import dataclass, field
from pathlib import Path
from ..store.base import GraphStore, Ref
from .python_ast import REQ_ID

FMT = "%x1e%H%x1f%P%x1f%an%x1f%cI%x1f%ct%x1f%aI%x1f%B%x1f"     # record sep, then unit-sep separated fields
NUMSTAT = re.compile(r"^(\d+|-)\t(\d+|-)\t")


class GitError(RuntimeError):
    pass


@dataclass
class FileChange:
    status: str                      # A M D R C T
    path: str
    old_path: str | None = None
    additions: int | None = None
    deletions: int | None = None


@dataclass
class CommitInfo:
    sha: str
    parents: list
    author: str
    committed_at: str
    ts: int
    authored_at: str
    message: str
    changes: list = field(default_factory=list)


def _git(root, *args) -> str:
    r = subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=false", *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    if r.returncode != 0:
        raise GitError(r.stderr.strip() or f"git {args[0]} failed")
    return r.stdout


def parse_log(out: str) -> list[CommitInfo]:
    commits = []
    for chunk in out.split("\x1e"):
        f = chunk.split("\x1f", 7)
        if len(f) < 8:
            continue
        sha, parents, author, c_iso, c_ts, a_iso, body, rest = f
        raw, nums = [], []
        for line in rest.splitlines():
            if line.startswith(":"):
                meta, *paths = line.split("\t")
                raw.append((meta.split()[-1], paths))
            elif NUMSTAT.match(line):
                a, d = line.split("\t")[:2]
                nums.append((None if a == "-" else int(a), None if d == "-" else int(d)))
        aligned = len(nums) == len(raw)                  # git prints both blocks in the same file order
        changes = []
        for i, (status, paths) in enumerate(raw):
            a, d = nums[i] if aligned else (None, None)
            if status[0] in "RC" and len(paths) >= 2:
                changes.append(FileChange(status[0], paths[1], paths[0], a, d))
            else:
                changes.append(FileChange(status[0], paths[0], None, a, d))
        msg = body.strip()
        commits.append(CommitInfo(sha.strip(), parents.split(), author, c_iso, int(c_ts), a_iso, msg, changes))
    return commits


def extract_git_history(store: GraphStore, root, repo_name: str, max_commits: int = 1000, since: str | None = None) -> dict:
    root = Path(root).resolve()
    try:
        _git(root, "rev-parse", "--is-inside-work-tree")
        head = _git(root, "rev-parse", "HEAD").strip()
        tracked = set(_git(root, "ls-files").splitlines())
    except (GitError, OSError, subprocess.SubprocessError) as e:
        return {"skipped": f"no usable git history: {e}"}

    repo = store.upsert_node("Repository", {"name": repo_name, "root": str(root)})
    prev = (store.get(repo) or {}).get("history_head")
    rng: list[str] = []
    if prev:
        try:
            _git(root, "cat-file", "-e", f"{prev}^{{commit}}")
            rng = [f"{prev}..HEAD"]
        except GitError:
            prev = None                                   # history was rewritten: fall back to a full read
    args = ["log", "--raw", "--numstat", "-M", "--no-color", "--relative", f"--format={FMT}", "-n", str(max_commits)]
    if since:
        args.append(f"--since={since}")
    commits = parse_log(_git(root, *args, *rng, "--", "."))

    touched: set[str] = set()
    refs = 0
    for c in reversed(commits):                           # oldest first so parents already exist
        subject = c.message.splitlines()[0][:200] if c.message else ""
        ids = list(dict.fromkeys(REQ_ID.findall(c.message)))
        known = [r for r in ids if (store.get(Ref("Requirement", r)) or {}).get("status", "x") != "unresolved"
                 and store.get(Ref("Requirement", r)) is not None]
        cref = store.upsert_node("Commit", {
            "sha": c.sha, "short": c.sha[:8], "message": subject, "author": c.author, "committed_at": c.committed_at,
            "authored_at": c.authored_at, "ts": c.ts, "repo": repo_name, "parent_count": len(c.parents),
            "files_changed": len(c.changes), "additions": sum(x.additions or 0 for x in c.changes),
            "deletions": sum(x.deletions or 0 for x in c.changes), "unresolved_refs": [r for r in ids if r not in known][:20]})
        store.upsert_edge(repo, "CONTAINS", cref)
        for p in c.parents:
            if store.get(Ref("Commit", p)) is not None:
                store.upsert_edge(cref, "HAS_PARENT", Ref("Commit", p))
        for rid in known:
            store.upsert_edge(cref, "REFERENCES", Ref("Requirement", rid), {"source": "commit-message"})
            refs += 1
        for ch in c.changes:
            props = {"ts": c.ts, "committed_at": c.committed_at, "change_type": ch.status,
                     "additions": ch.additions, "deletions": ch.deletions, "old_path": ch.old_path}
            fref = store.upsert_node("File", {"path": ch.path, "repo": repo_name, "exists": ch.path in tracked})
            store.upsert_edge(fref, "CHANGED_IN", cref, props)
            touched.add(ch.path)
            if ch.old_path and ch.status == "R":          # keep both names; the old one ends here
                old = store.upsert_node("File", {"path": ch.old_path, "repo": repo_name, "exists": ch.old_path in tracked})
                store.upsert_edge(fref, "RENAMED_FROM", old, {"sha": c.sha, "ts": c.ts})
                store.upsert_edge(old, "CHANGED_IN", cref, {**props, "change_type": "D", "renamed_to": ch.path})
                touched.add(ch.old_path)

    for p in touched:                                     # per-file temporal summary, recomputed from the graph
        hist = sorted((n for n in store.neighbors(Ref("File", p), "CHANGED_IN", "out") if n.eprops.get("ts") is not None),
                      key=lambda n: n.eprops["ts"])
        if hist:
            f, l = hist[0], hist[-1]
            store.upsert_node("File", {"path": p, "repo": repo_name, "commit_count": len(hist),
                                       "first_commit_at": f.eprops["committed_at"], "first_commit_ts": f.eprops["ts"],
                                       "last_commit_at": l.eprops["committed_at"], "last_commit_ts": l.eprops["ts"],
                                       "last_commit_sha": l.ref.key[:12], "last_author": l.props.get("author")})
    store.upsert_node("Repository", {"name": repo_name, "history_head": head})
    return {"commits_added": len(commits), "files_touched": len(touched), "requirement_refs": refs,
            "head": head[:12], "incremental": bool(prev), "truncated": len(commits) >= max_commits}

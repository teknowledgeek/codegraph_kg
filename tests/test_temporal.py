import shutil, subprocess, os
from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient
from codegraph import MemoryStore, Ref, ingest
from codegraph.api import create_app
from codegraph.demo_history import build_demo_repo
from codegraph.temporal import TemporalService, to_epoch
from conftest import DEMO

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
PROC = "src/billing/payments/processor.py"


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    return build_demo_repo(tmp_path_factory.mktemp("h") / "demo")


@pytest.fixture()
def g(repo):
    s = MemoryStore()
    rep = ingest(s, repo, "billing-demo", "architecture.yaml", requirement_files=["requirements.md"], git_history={})
    return s, rep, TemporalService(s)


def test_every_commit_becomes_a_timestamped_node(g):
    s, rep, _ = g
    assert rep["history"]["commits_added"] == 9 and rep["history"]["requirement_refs"] == 5
    commits = s.nodes("Commit")
    assert len(commits) == 9 and all(isinstance(c["ts"], int) and c["committed_at"] for c in commits)
    gw = next(c for c in commits if c["message"].startswith("Add Stripe gateway"))       # authored at 14:30 +05:30
    assert gw["ts"] == int(datetime(2026, 1, 20, 9, 0, tzinfo=timezone.utc).timestamp())
    assert gw["committed_at"].endswith("+05:30") and gw["author"] == "Dev Patel"
    assert s.stats()["edges"]["HAS_PARENT"] == 8


def test_each_file_edge_carries_the_commit_timestamp(g):
    s, _, _ = g
    edges = s.neighbors(Ref("File", PROC), "CHANGED_IN")
    assert len(edges) == 2
    for n in edges:
        assert n.eprops["ts"] == n.props["ts"] and n.eprops["committed_at"] == n.props["committed_at"]
        assert n.eprops["change_type"] in {"A", "M"}
    f = s.get(Ref("File", PROC))                                 # summary properties live on the File node itself
    assert f["commit_count"] == 2 and f["first_commit_at"].startswith("2026-02-05") and f["last_commit_at"].startswith("2026-03-15")
    assert f["last_author"] == "Asha Rao"


def test_file_history_rename_delete_and_as_of(g):
    s, _, t = g
    h = t.file_history("src/billing/utils.py")
    assert h["lineage"] == ["src/billing/utils.py", "src/billing/helpers.py"]
    assert [(r["change_type"], r["path_at_commit"]) for r in h["history"]] == [("R", "src/billing/utils.py"), ("A", "src/billing/helpers.py")]
    dbg = t.file_history("src/billing/temp_debug.py")
    assert dbg["exists"] is False and [r["change_type"] for r in dbg["history"]] == ["D", "A"]
    assert t.file_as_of(PROC, "2026-02-10")["version"]["message"].startswith("REQ-104: payment processor")
    assert t.file_as_of(PROC, "2026-01-01")["existed"] is False
    assert t.file_as_of("src/billing/temp_debug.py", "2026-04-02T12:00:00Z")["existed"] is True
    assert t.file_as_of("src/billing/temp_debug.py", "2026-05-01")["existed"] is False
    assert s.get(Ref("File", "src/billing/helpers.py"))["exists"] is False
    assert not s.neighbors(Ref("File", "src/billing/temp_debug.py"), "IMPLEMENTS_ARCH")   # deleted files are not mapped to components


def test_window_changes_and_requirement_impact(g):
    _, _, t = g
    c = t.changes("2026-03-01", "2026-03-31")
    assert c["commit_count"] == 3
    assert {r["id"] for r in c["requirements_affected"]} == {"REQ-104", "REQ-110"}
    only = t.changes("2026-03-01", "2026-03-31", path_prefix="src/orders/")
    assert only["commit_count"] == 1 and {f["path"] for f in only["files"]} == {"src/orders/checkout.py", "src/orders/__init__.py"}
    assert t.changes(since="2027-01-01")["commit_count"] == 0


def test_hotspots_cochange_and_stale_tests(g):
    _, _, t = g
    assert t.hotspots(1)[0]["path"] == PROC
    assert any(c["path"] == "src/billing/helpers.py" for c in t.cochange("src/billing/models.py", min_support=1)["coupled"])
    rt = t.requirement_timeline("REQ-104")
    assert rt["commit_count"] == 3 and rt["first_commit_at"].startswith("2026-02-05") and rt["last_commit_at"].startswith("2026-03-15")
    assert [x["test_file"] for x in rt["tests_older_than_code"]] == ["tests/test_processor.py"]   # code changed after its test
    assert t.commit(t.file_history(PROC)["history"][0]["short"])["files"][0]["path"] == PROC     # abbreviated sha works


def test_incremental_reingest_only_reads_new_commits(repo, tmp_path):
    work = tmp_path / "w"; shutil.copytree(repo, work)
    s = MemoryStore()
    ingest(s, work, "r", "architecture.yaml", requirement_files=["requirements.md"], git_history={})
    (work / "src/billing/models.py").write_text((work / "src/billing/models.py").read_text() + "\n# change\n")
    env = {**os.environ, "GIT_AUTHOR_DATE": "2026-05-01T10:00:00 +0000", "GIT_COMMITTER_DATE": "2026-05-01T10:00:00 +0000",
           "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@x"}
    subprocess.run(["git", "-C", str(work), "commit", "-qam", "REQ-104: touch models"], check=True, env=env)
    rep = ingest(s, work, "r", "architecture.yaml", requirement_files=["requirements.md"], git_history={})
    assert rep["history"]["commits_added"] == 1 and rep["history"]["incremental"] is True
    assert len(s.nodes("Commit")) == 10
    assert s.get(Ref("File", "src/billing/models.py"))["last_commit_at"].startswith("2026-05-01")
    assert s.get(Ref("File", "src/billing/models.py"))["commit_count"] == 2


def test_ticket_like_tokens_do_not_create_bogus_links(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.py").write_text("x = 1\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@x"}
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "Use SHA-256 and UTF-8 (see REQ-999)"], check=True, env=env)
    s = MemoryStore()
    ingest(s, tmp_path, "r", git_history={})
    c = s.nodes("Commit")[0]
    assert set(c["unresolved_refs"]) == {"SHA-256", "UTF-8", "REQ-999"}
    assert s.nodes("Requirement") == [] and "REFERENCES" not in s.stats()["edges"]      # no stub pollution


def test_non_git_directory_is_skipped_gracefully(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    s = MemoryStore()
    assert "skipped" in ingest(s, tmp_path, "r", git_history={})["history"]


def test_to_epoch_formats():
    assert to_epoch("2026-03-01") == to_epoch("2026-03-01T00:00:00Z") == to_epoch("2026-03-01T05:30:00+05:30")
    assert to_epoch(1772323200) == 1772323200 and to_epoch(None, 7) == 7
    with pytest.raises(ValueError):
        to_epoch("last tuesday")


def test_history_api(repo, monkeypatch):
    monkeypatch.setenv("ALLOWED_ROOTS", str(repo.parent)); monkeypatch.delenv("API_KEY", raising=False)
    c = TestClient(create_app(MemoryStore()))
    r = c.post("/ingest", json={"repo_path": str(repo), "repo_name": "billing-demo", "architecture_file": "architecture.yaml",
                                "requirement_files": ["requirements.md"], "git_history": True})
    assert r.status_code == 200 and r.json()["history"]["commits_added"] == 9
    h = c.get("/history/file", params={"path": "src/billing/utils.py"}).json()
    assert h["lineage"][-1] == "src/billing/helpers.py" and h["history"][0]["committed_at"].startswith("2026-03-20")
    assert c.get("/history/file/as-of", params={"path": PROC, "at": "2026-02-10"}).json()["existed"] is True
    sha = h["history"][0]["sha"]
    assert c.get(f"/history/commit/{sha[:8]}").json()["files"][0]["change_type"] in {"R", "D"}
    assert c.get("/history/changes", params={"since": "2026-03-01", "until": "2026-03-31"}).json()["commit_count"] == 3
    assert c.get("/history/hotspots").json()["hotspots"][0]["path"] == PROC
    assert c.get("/history/requirement/REQ-104").json()["commit_count"] == 3
    assert c.get("/history/changes", params={"since": "garbage"}).status_code == 422
    assert c.get("/history/commit/deadbeef00").status_code == 404
    assert c.get("/history/file", params={"path": "nope.py"}).status_code == 404

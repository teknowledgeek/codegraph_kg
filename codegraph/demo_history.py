"""Builds a deterministic, dated git history from examples/billing_demo so the temporal features can be tried:
   python -m codegraph.demo_history [target_dir]      (default: examples/billing_demo_git)
Includes renames, a delete, two authors, requirement ids in commit messages and a code change after the tests."""
from __future__ import annotations
import os, shutil, subprocess, sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "examples" / "billing_demo"
A, B = ("Asha Rao", "asha@example.com"), ("Dev Patel", "dev@example.com")


def _read(rel: str) -> str:
    return (SRC / rel).read_text()


def build_demo_repo(target) -> Path:
    t = Path(target)
    if t.exists():
        def _force(func, path, _exc):                     # .git object files are read-only on Windows
            os.chmod(path, 0o700)
            func(path)
        shutil.rmtree(t, **({"onexc": _force} if sys.version_info >= (3, 12) else {"onerror": _force}))
    t.mkdir(parents=True)
    run = lambda *a, env=None: subprocess.run(["git", "-C", str(t), *a], check=True, capture_output=True, text=True, env=env)
    run("init", "-q")
    run("symbolic-ref", "HEAD", "refs/heads/main")
    final_proc = _read("src/billing/payments/processor.py")
    steps = [
        ("2026-01-10T10:00:00 +0000", A, "Initial billing models, helpers and docs", {
            "src/billing/__init__.py": "", "src/billing/payments/__init__.py": "", "src/billing/models.py": _read("src/billing/models.py"),
            "src/billing/helpers.py": _read("src/billing/utils.py"), "requirements.md": _read("requirements.md"),
            "architecture.yaml": _read("architecture.yaml")}),
        ("2026-01-20T14:30:00 +0530", B, "Add Stripe gateway. Implements REQ-105", {
            "src/billing/payments/gateway.py": _read("src/billing/payments/gateway.py")}),
        ("2026-02-05T09:00:00 +0000", A, "REQ-104: payment processor with idempotent retries", {
            "src/billing/payments/processor.py": final_proc.replace("retries=3", "retries=2")}),
        ("2026-02-14T16:45:00 +0000", B, "Add tests for REQ-104", {"tests/test_processor.py": _read("tests/test_processor.py")}),
        ("2026-03-01T11:00:00 +0000", A, "REQ-110: checkout triggers a payment", {
            "src/orders/__init__.py": "", "src/orders/checkout.py": _read("src/orders/checkout.py")}),
        ("2026-03-15T08:20:00 +0000", A, "REQ-104: raise default retries to three", {"src/billing/payments/processor.py": final_proc}),
        ("2026-03-20T13:00:00 +0000", B, "Rename helpers to utils", "RENAME"),
        ("2026-04-02T10:00:00 +0000", B, "Add temporary debug helper", {"src/billing/temp_debug.py": "def dump(x):\n    print(x)\n"}),
        ("2026-04-03T10:00:00 +0000", B, "Remove debug helper", "REMOVE"),
    ]
    for when, (name, email), msg, change in steps:
        if change == "RENAME":
            run("mv", "src/billing/helpers.py", "src/billing/utils.py")
        elif change == "REMOVE":
            run("rm", "-q", "src/billing/temp_debug.py")
        else:
            for rel, text in change.items():
                p = t / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        run("add", "-A")
        env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name,
               "GIT_COMMITTER_EMAIL": email, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        run("commit", "-q", "-m", msg, env=env)
    return t


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else SRC.parent / "billing_demo_git"
    print(f"built {build_demo_repo(dest)} with 9 dated commits")

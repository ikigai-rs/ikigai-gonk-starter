"""A fresh clone per item, and no hooks in the loop's own git (ledger item 5705). Each item starts
from a full clone of the configured remote that no earlier item could change; the loop's git
runs with hooks and fsmonitor off; a `.source` an older version kept is never used again, and a
worktree that hangs from it (a parked item's among them) is finished and cleaned up once.
A scratch origin, the in-memory ledger and the fake agent; nothing reaches a network."""

from __future__ import annotations

import contextlib
import io
import os
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

from test_worker_ask import FIXTURES
from worker_support import FakeLedger, Rig, git, worker

# Every hook git may run for the commands the loop uses: clone, checkout, fetch, commit, push,
# worktree, branch, gc. Each appends its name to the marker file, unless it runs under an agent
# (whose TMPDIR is the job's own directory, never the loop's): the agent's git is the agent's
# business, the loop's is what is tested here. Nor does one that runs in the bare origin, at the
# receiving end of a push: that is the server's git, not the loop's.
HOOKS = (
    "post-checkout", "post-merge", "pre-commit", "prepare-commit-msg", "commit-msg",
    "post-commit", "pre-push", "reference-transaction", "post-rewrite", "pre-auto-gc",
    "post-index-change", "fsmonitor-watchman", "push-to-checkout",
)  # fmt: skip


OFF = ("-c", f"core.hooksPath={os.devnull}")


def hook_dir(where: Path, marker: Path) -> Path:
    where.mkdir(parents=True, exist_ok=True)
    for name in HOOKS:
        hook = where / name
        hook.write_text(
            "#!/bin/sh\n"
            f'[ "${{TMPDIR:-}}" = "{os.environ.get("TMPDIR", "")}" ] || exit 0\n'
            # a push's receiving end (the scratch origin, a bare repository) is the server's
            'case "$PWD" in *.git) exit 0;; esac\n'
            f'echo "{name} $PWD" >> "{marker}"\n'
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    return where


def quiet(test) -> None:
    out = contextlib.redirect_stdout(io.StringIO())
    out.__enter__()
    test.addCleanup(out.__exit__, None, None, None)


class FreshClones(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.rig.configure()
        self.w = self.rig.worker(FakeLedger())
        self.repo = self.w.wc.repos["lib"]
        self.main = git("rev-parse", "main", cwd=self.rig.origin).strip()

    def test_what_item_1_left_in_its_clone_has_no_effect_on_item_2(self):
        first = worker.make_workspace(self.w.root, self.repo, 1)
        self.assertTrue((first.path / ".git").is_dir(), "a clone of its own, not a worktree")
        marker = self.rig.tmp / "hooks-ran"
        hooks = hook_dir(first.path / ".git" / "hooks", marker)
        git("config", "core.hooksPath", str(hooks), cwd=first.path)
        nothing = "+refs/heads/nothing:refs/x"
        git("config", "--replace-all", "remote.origin.fetch", nothing, cwd=first.path)
        (first.path / "PLANTED.txt").write_text("planted\n")
        git("add", "PLANTED.txt", cwd=first.path)
        git("-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "planted", cwd=first.path)
        planted = git("rev-parse", "HEAD", cwd=first.path).strip()
        git("update-ref", "refs/remotes/origin/main", planted, cwd=first.path)
        marker.unlink(missing_ok=True)  # what the planting ran: only the loop's git counts now

        second = worker.make_workspace(self.w.root, self.repo, 2)

        self.assertNotEqual(second.path, first.path)
        self.assertEqual(git("rev-parse", "HEAD", cwd=second.path).strip(), self.main)
        self.assertEqual(git("rev-parse", "origin/main", cwd=second.path).strip(), self.main)
        (second.path / "MINE.txt").write_text("mine\n")
        git("add", "MINE.txt", cwd=second.path)
        git("-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "mine", cwd=second.path)
        own = git("rev-list", f"{self.main}..HEAD", cwd=second.path).split()
        self.assertEqual(len(own), 1, "the branch holds only its own commit")
        self.assertNotIn(planted, git("rev-list", "--all", cwd=second.path))
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
        self.assertFalse((self.w.root / "lib" / ".source").exists())

    def test_no_shared_object_store_reference_or_partial_clone(self):
        ws = worker.make_workspace(self.w.root, self.repo, 1)
        self.assertFalse((ws.path / ".git" / "objects" / "info" / "alternates").exists())
        config = (ws.path / ".git" / "config").read_text()
        self.assertNotIn("promisor", config)
        self.assertNotIn("partialclone", config)

    def test_a_review_job_at_a_commit_no_branch_reaches_starts_there(self):
        seed = self.rig.tmp / "pr"
        git("clone", "-q", str(self.rig.origin), str(seed))
        (seed / "PR.txt").write_text("a pull request's head\n")
        git("add", "PR.txt", cwd=seed)
        git("commit", "-q", "-m", "pr", cwd=seed)
        head = git("rev-parse", "HEAD", cwd=seed).strip()
        git("push", "-q", "origin", "HEAD:refs/pull/1/head", cwd=seed)
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.rig.origin)
        ws = worker.make_workspace(self.w.root, self.repo, 7, start=head)
        self.assertEqual(git("rev-parse", "HEAD", cwd=ws.path).strip(), head)

    def test_a_kept_trees_branch_is_read_without_git(self):
        ws = worker.make_workspace(self.w.root, self.repo, 1)
        with patch.object(worker, "git", side_effect=AssertionError("git ran")):
            self.assertEqual(worker.tree_branch(ws.path), ws.branch)
            worker.remove_workspace(ws)
        self.assertFalse(ws.path.exists())

    def test_a_program_named_as_fsmonitor_never_runs_in_the_loops_git(self):
        ws = worker.make_workspace(self.w.root, self.repo, 1)
        marker = self.rig.tmp / "fsmonitor-ran"
        program = self.rig.tmp / "monitor"
        program.write_text(f'#!/bin/sh\necho ran >> "{marker}"\n')
        program.chmod(0o755)
        git("config", "core.fsmonitor", str(program), cwd=ws.path)
        git("status", "--porcelain", cwd=ws.path)
        self.assertTrue(marker.exists(), "git on its own runs it: the fixture works")
        marker.unlink()
        self.assertEqual(worker.git("status", "--porcelain", cwd=ws.path).returncode, 0)
        self.assertFalse(marker.exists())

    def test_the_loops_git_never_asks_for_a_password(self):
        show = 'alias.asks=!printf %s "$GIT_TERMINAL_PROMPT"'
        for env in (None, {**os.environ, "GIT_TERMINAL_PROMPT": "1"}):
            self.assertEqual(worker.git("-c", show, "asks", env=env).stdout, "0")

    def test_a_start_that_fails_leaves_no_clone(self):
        with self.assertRaises(worker.StepFailed):
            worker.make_workspace(self.w.root, self.repo, 7, start="0" * 40)
        self.assertEqual(list((self.w.root / "lib").iterdir()), [])


class NoHooks(unittest.TestCase):
    """No hook runs during any git command of the loop: a run, a park and its return, the
    cleanup. The hooks are this account's (a global `core.hooksPath`), so every clone has them."""

    def setUp(self):
        self.rig = Rig(self)
        quiet(self)
        self.marker = self.rig.tmp / "hooks-ran"
        hooks = hook_dir(self.rig.tmp / "global-hooks", self.marker)
        config = self.rig.tmp / "gitconfig"
        config.write_text(f"[core]\n\thooksPath = {hooks}\n")
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)})
        env.start()
        self.addCleanup(env.stop)
        self.ledger = FakeLedger(epochs=True)

    def ran(self) -> str:
        return self.marker.read_text() if self.marker.exists() else ""

    def test_a_run_and_its_cleanup(self):
        n = self.ledger.file("Fix", ["worker:w1", "repo:lib"])
        self.rig.configure()
        outcome = self.rig.worker(self.ledger).run_once()
        self.assertEqual(outcome.number, n, outcome.summary)
        self.assertEqual(self.ran(), "")

    def test_a_park_and_its_return(self):
        self.rig.harness = "claude"
        self.rig.agent_flags = ["--emit", str(FIXTURES / "claude-result.json"), "--ask", "A?"]
        n = self.ledger.file("Fix", ["worker:w1", "repo:lib"])
        self.rig.configure(asks="true")
        self.assertEqual(self.rig.worker(self.ledger).run_once().code, worker.PARKED)
        self.ledger.answer_question(n, "A.")
        self.rig.agent_flags = ["--emit", str(FIXTURES / "claude-result.json")]
        outcome = self.rig.worker(self.ledger).run_once()
        self.assertEqual((outcome.number, outcome.code), (n, worker.HANDED_BACK), outcome.summary)
        self.assertEqual(self.ran(), "")

    def test_a_kept_trees_reclaim_and_prune(self):
        self.rig.configure()
        w = self.rig.worker(self.ledger)
        repo = w.wc.repos["lib"]
        kept = worker.make_workspace(w.root, repo, 1)
        legacy = legacy_worktree(self.rig, w.root, 2)
        for tree in (kept.path, legacy):
            worker.remove_item_tree(tree)
            self.assertFalse(tree.exists())
        self.assertEqual(self.ran(), "")


def legacy_worktree(rig: Rig, root: Path, number: int, branch: str | None = None) -> Path:
    """What an older version left: `<root>/lib/.source`, and a worktree of it for item N."""
    home = root / "lib"
    home.mkdir(parents=True, exist_ok=True)
    source = home / ".source"
    if not source.exists():
        git(*OFF, "clone", "-q", "--no-checkout", str(rig.origin), str(source))
    tree = home / f"item-{number}"
    branch = branch or f"worker/item-{number}-19990101T000000"
    start = "origin/main"
    if branch in git("branch", "-r", cwd=source):
        start = f"origin/{branch}"
    git(*OFF, "worktree", "add", "-q", "-B", branch, str(tree), start, cwd=source)
    return tree


class TheUpgrade(unittest.TestCase):
    """What an older version left under the work root."""

    def setUp(self):
        self.rig = Rig(self)
        quiet(self)
        self.ledger = FakeLedger(epochs=True)

    def test_a_legacy_worktree_is_removed_through_source_with_its_branch(self):
        self.rig.configure()
        w = self.rig.worker(self.ledger)
        tree = legacy_worktree(self.rig, w.root, 3)
        source = w.root / "lib" / ".source"
        self.assertTrue(worker.is_kept_tree(tree))
        self.assertEqual(worker.tree_branch(tree), "worker/item-3-19990101T000000")
        worker.remove_item_tree(tree)
        self.assertFalse(tree.exists())
        self.assertNotIn(str(tree), git("worktree", "list", cwd=source))
        self.assertNotIn("item-3", git("branch", cwd=source))
        self.assertTrue(source.exists(), "nothing deletes .source: it may hold unpushed work")

    def test_a_new_item_never_uses_source(self):
        self.rig.configure()
        w = self.rig.worker(self.ledger)
        legacy_worktree(self.rig, w.root, 3)
        source = w.root / "lib" / ".source"
        git("config", "remote.origin.url", "/nowhere", cwd=source)  # as if moved: never read
        ws = worker.make_workspace(w.root, w.wc.repos["lib"], 4)
        self.assertTrue((ws.path / ".git").is_dir())
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=source).count("worktree "), 2)

    def test_a_parked_item_made_by_the_older_version_comes_back_and_finishes(self):
        self.rig.harness = "claude"
        self.rig.agent_flags = ["--emit", str(FIXTURES / "claude-result.json"), "--ask", "A?"]
        n = self.ledger.file("Fix", ["worker:w1", "repo:lib"])
        self.rig.configure(asks="true")
        w = self.rig.worker(self.ledger)
        self.assertEqual(w.run_once().code, worker.PARKED)
        [rec] = w.parked.all("acme")
        # The older version parked it from a worktree of `.source`, and was stopped before it
        # removed that worktree: it is still there, at the path the session knows.
        at = Path(rec.path)
        self.assertFalse(at.exists())
        tree = legacy_worktree(self.rig, w.root, n, branch=rec.branch)
        self.assertEqual(tree, at)
        self.assertTrue((at / ".git").is_file())
        source = w.root / "lib" / ".source"

        self.ledger.answer_question(n, "A.")
        self.rig.agent_flags = ["--emit", str(FIXTURES / "claude-result.json")]
        outcome = self.rig.worker(self.ledger).run_once()

        self.assertEqual((outcome.number, outcome.code), (n, worker.HANDED_BACK), outcome.summary)
        listed = git("worktree", "list", "--porcelain", cwd=source)
        self.assertEqual(listed.count("worktree "), 1, "nothing hangs from .source any more")
        self.assertNotIn(rec.branch, git("branch", cwd=source))
        files = git("ls-tree", "--name-only", rec.branch, cwd=self.rig.origin).split()
        self.assertIn("UNFINISHED.txt", files)


if __name__ == "__main__":
    unittest.main()

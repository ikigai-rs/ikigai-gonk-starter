"""Each job's own temporary directory, and the hand-back's item check (ledger item 5355).

A worker once posted, as one pull request's description, the description of another: a file
an earlier job had written to the machine's shared /tmp under the same name. Each job now gets
a directory of its own as TMPDIR, TMP and TEMP, removed when the job ends however it ends; a
loop removes the directories of jobs whose loop no longer runs; and the hand-back says, in one
line, when the description does not name the item it is evidence for.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from worker_support import FakeLedger, Rig, worker


def evidence_comments(item: dict) -> list[str]:
    return [c["text"] for c in item["comments"] if c["text"].startswith("Evidence:")]


class Jobs(unittest.TestCase):
    def setUp(self):
        self.ledger = FakeLedger()
        self.rig = Rig(self)
        self.base = self.rig.tmp / "t"  # the jobs' temporary directories, hermetic
        self.base.mkdir()
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def make_worker(self, **config) -> worker.Worker:
        path = self.rig.configure(**config)
        w = self.rig.worker(self.ledger, path)
        w.tmp_bases = [self.base]
        return w

    def seen(self, n: int) -> dict:
        return json.loads((self.rig.record / f"tmp-{n}.json").read_text())

    def assert_nothing_left(self):
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), [])

    def test_two_jobs_writing_one_name_never_see_each_others_file(self):
        a = self.ledger.file("Job A", ["worker:w1", "repo:lib"])
        b = self.ledger.file("Job B", ["worker:w2", "repo:other"])
        workers, outcomes = {}, {}
        for n, name, repo in ((a, "w1", "lib"), (b, "w2", "other")):
            # A stub gh of its own for each: the stub's state file is not shared safely.
            self.rig.gh_state = self.rig.tmp / f"gh-{name}.json"
            self.rig.gh_state.write_text(json.dumps({"slug": f"acme/{repo}"}))
            text = f"The description of ledger #{n}, from job {name} in {repo}.\n"
            self.rig.agent_flags = ["--sleep", "1", "--tmp-body", text]
            workers[n] = self.make_worker(
                file=f"worker-{name}.toml",
                labels=json.dumps([f"worker:{name}"]),
                holder=f'"{name}"',
            )

        self.assertNotEqual(workers[a].wc.loop_dir, workers[b].wc.loop_dir)

        def run(n):
            outcomes[n] = workers[n].run_once()

        threads = [threading.Thread(target=run, args=(n,)) for n in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for n in (a, b):
            self.assertEqual(outcomes[n].code, worker.HANDED_BACK, outcomes[n].summary)
            self.assertIsNotNone(workers[n].attempts.seen("acme", n))
        # The two runs overlapped: each started before the other finished.
        started = {n: float((self.rig.record / f"started-{n}").read_text()) for n in (a, b)}
        finished = {n: float((self.rig.record / f"finished-{n}").read_text()) for n in (a, b)}
        self.assertLess(started[a], finished[b])
        self.assertLess(started[b], finished[a])
        dirs = set()
        for n in (a, b):
            seen = self.seen(n)
            # Each found its directory empty and private, under every name, outside its worktree.
            self.assertIsNone(seen["found"])
            self.assertEqual(seen["entries"], [])
            self.assertEqual(seen["mode"], "0o700")
            tmp = Path(seen["env"]["TMPDIR"])
            self.assertEqual(seen["env"], {"TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp)})
            self.assertEqual(tmp.parent, self.base)
            self.assertRegex(tmp.name, rf"^gonk-{n}-p{os.getpid()}-")
            cwd = Path((self.rig.record / f"cwd-{n}").read_text())
            self.assertFalse(tmp.is_relative_to(cwd))
            dirs.add(tmp)
            # The description posted is the one this job wrote.
            [comment] = evidence_comments(self.ledger.items[n])
            self.assertNotIn("Item check", comment)
        self.assertEqual(len(dirs), 2)
        bodies = [
            pr["body"]
            for name in ("w1", "w2")
            for pr in json.loads((self.rig.tmp / f"gh-{name}.json").read_text())["prs"]
        ]
        for n in (a, b):
            [mine] = [body for body in bodies if f"ledger #{n}," in body]
            self.assertNotIn(f"ledger #{b if n == a else a},", mine)
        self.assert_nothing_left()

    def test_the_brief_names_the_directory_and_says_to_read_the_description_back(self):
        n = self.ledger.file("Brief", ["worker:w1", "repo:lib"])
        self.rig.agent_flags = ["--tmp-body", f"ledger #{n}"]
        outcome = self.make_worker().run_once()
        self.assertEqual(outcome.code, worker.HANDED_BACK, outcome.summary)
        prompt = self.rig.prompt(n)
        tmp = self.seen(n)["env"]["TMPDIR"]
        self.assertIn(f"under\n   {tmp}, which is $TMPDIR", prompt)
        self.assertIn("Never\n   write one straight into /tmp", prompt)
        self.assertIn(f"`ledger #{n}`", prompt)
        self.assertIn("gh pr view <PR> --json body --jq .body", prompt)

    def test_nothing_is_left_after_a_failure(self):
        n = self.ledger.file("Fails", ["worker:w1", "repo:lib"])
        self.rig.agent_flags = ["--no-pr", "--exit", "1", "--tmp-body", "x"]
        outcome = self.make_worker().run_once()
        self.assertEqual(outcome.code, worker.NOT_HANDED_BACK, outcome.summary)
        self.assertTrue(self.seen(n)["env"]["TMPDIR"])
        self.assert_nothing_left()

    def test_nothing_is_left_when_the_agent_does_not_start(self):
        self.rig.agent_program = [str(self.rig.tmp / "no-such-agent")]
        n = self.ledger.file("No agent", ["worker:w1", "repo:lib"])
        outcome = self.make_worker().run_once()
        self.assertEqual(outcome.code, worker.ERROR, outcome.summary)
        self.assertIn("did not start", outcome.summary)
        self.assertEqual(self.ledger.items[n]["claim"], None)
        self.assert_nothing_left()

    def test_nothing_is_left_when_the_worker_is_stopped(self):
        n = self.ledger.file("Stopped", ["worker:w1", "repo:lib"])
        self.rig.agent_flags = ["--sleep", "60", "--tmp-body", "x"]
        w = self.make_worker()

        def stop():
            while not (self.rig.record / f"tmp-{n}.json").exists():
                time.sleep(0.05)
            w.shutdown.set()

        thread = threading.Thread(target=stop)
        thread.start()
        outcome = w.run_once()
        thread.join()
        self.assertEqual(outcome.code, worker.NOT_HANDED_BACK, outcome.summary)
        self.assertIn("the worker was stopped", outcome.summary)
        self.assert_nothing_left()

    def test_nothing_is_left_when_the_budget_runs_out(self):
        n = self.ledger.file("Overrun", ["worker:w1", "repo:lib"])
        self.rig.agent_flags = ["--sleep", "60", "--tmp-body", "x"]
        outcome = self.make_worker(budget='"1s"').run_once()
        self.assertEqual(outcome.code, worker.NOT_HANDED_BACK, outcome.summary)
        self.assertTrue(self.seen(n)["env"]["TMPDIR"])
        self.assert_nothing_left()


class ItemCheck(unittest.TestCase):
    def setUp(self):
        self.ledger = FakeLedger()
        self.rig = Rig(self)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def hand_back(self, description: str) -> tuple[int, list[str]]:
        n = self.ledger.file("Checked", ["worker:w1", "repo:lib"])
        self.rig.agent_flags = ["--pr-body", description.replace("{n}", str(n))]
        self.rig.configure()
        outcome = self.rig.worker(self.ledger).run_once()
        self.assertEqual(outcome.code, worker.HANDED_BACK, outcome.summary)  # never refused
        [comment] = evidence_comments(self.ledger.items[n])
        return n, comment.splitlines()

    def test_a_description_naming_another_item_is_said_on_the_hand_back(self):
        n, lines = self.hand_back("Fix the ikigai-ui view (ledger #4242).\n")
        self.assertEqual(lines[0], "Evidence: https://github.com/acme/lib/pull/1")
        self.assertEqual(
            lines[2],
            "Item check: the pull request's description names ledger #4242, not this item "
            f"(ledger #{n}): it may be another job's description.",
        )

    def test_a_description_naming_no_item_is_said_too(self):
        n, lines = self.hand_back("A fix.\n")
        self.assertEqual(
            lines[2],
            f"Item check: the pull request's description does not name this item (ledger #{n}).",
        )

    def test_a_description_naming_its_own_item_says_nothing(self):
        for form in ("ledger #{n}", "ledger item {n}", "Ledger item #{n}", "acme#{n}"):
            with self.subTest(form=form):
                _, lines = self.hand_back(f"Fixes {form} (and see ledger #4242).\n")
                self.assertFalse(any(line.startswith("Item check") for line in lines), lines)

    def test_the_forms_an_item_is_named_by(self):
        text = (
            "ledger #12, ledger item 13, ledger items 14 and 15, acme#16, default#17, "
            "owner/repo#18, PR #19, #20, ledger #12 again"
        )
        self.assertEqual(worker.item_refs(text, "acme"), [12, 13, 14, 16, 17])
        self.assertIsNone(worker.item_check_line(text, "acme", 16))


class Directories(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(_tmpdir()))

    def test_a_job_directory_is_private_and_named_for_the_item_and_the_loop(self):
        tmp = worker.make_job_tmp(5355, [self.base])
        self.assertEqual(tmp.parent, self.base)
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        self.assertRegex(tmp.name, rf"^gonk-5355-p{os.getpid()}-[A-Za-z0-9_]{{8}}$")
        self.assertRegex(tmp.name, worker.JOB_TMP)
        self.assertNotEqual(tmp, worker.make_job_tmp(5355, [self.base]))
        # A base that cannot take it gives way to the next.
        missing = self.base / "missing"
        self.assertEqual(worker.make_job_tmp(1, [missing, self.base]).parent, self.base)
        with self.assertRaises(OSError):
            worker.make_job_tmp(1, [missing])

    def test_a_long_temporary_directory_gives_way_to_tmp_for_the_socket_limit(self):
        # A Mac's per-account directory is too long to leave a socket room: /tmp is used.
        macos = "/var/folders/zz/zyxvpxvq6csfxvn_n0000000000000/T/"
        self.assertEqual(worker.job_tmp_bases(macos), [Path("/tmp")])
        # A short one is kept, with /tmp after it.
        self.assertEqual(worker.job_tmp_bases("/var/tmp/w"), [Path("/var/tmp/w"), Path("/tmp")])
        longest = len("/tmp/") + worker.JOB_TMP_NAME_MAX
        self.assertLessEqual(longest + worker.SOCKET_ROOM, worker.SOCKET_PATH_MAX)
        name = worker.make_job_tmp(99999999, [self.base]).name
        self.assertEqual(len(name), len(f"gonk-99999999-p{os.getpid()}-") + 8)
        self.assertLessEqual(len(name), worker.JOB_TMP_NAME_MAX)

    def test_a_socket_fits_in_a_job_directory(self):
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("no Unix sockets here")
        tmp = worker.make_job_tmp(4294967295, worker.job_tmp_bases())
        self.addCleanup(worker.remove_tree, tmp)
        room = worker.SOCKET_PATH_MAX - len(str(tmp)) - 1
        self.assertGreaterEqual(room, worker.SOCKET_ROOM - 1)
        path = tmp / ("s" * min(room, 30))
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(path))
        self.assertTrue(path.exists())

    def test_leftovers_of_loops_that_no_longer_run_are_removed_and_nothing_else(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        gone = self.base / f"gonk-7-p{dead.pid}-abcdEF_1"
        mine = self.base / f"gonk-8-p{os.getpid()}-abcdEF_2"  # an earlier loop with my pid
        running = self.base / f"gonk-9-p{live.pid}-abcdEF_3"
        for d in (gone, mine, running):
            d.mkdir(mode=0o700)
            (d / "body.md").write_text("old\n")
        locked = gone / "ro"
        locked.mkdir()
        (locked / "f").write_text("read-only\n")
        locked.chmod(0o500)
        others = [self.base / "body.md", self.base / "gonk-starter-gates.abc123"]
        others[0].write_text("an old description\n")
        others[1].mkdir()
        removed = worker.sweep_job_tmp([self.base])
        self.assertEqual(sorted(removed), sorted([gone, mine]))
        self.assertFalse(gone.exists())
        self.assertFalse(mine.exists())
        self.assertTrue((running / "body.md").is_file())
        for other in others:
            self.assertTrue(other.exists(), other)
        # Once the loop runs a job, its own directory is not a leftover.
        job = worker.make_job_tmp(10, [self.base])
        self.assertEqual(worker.sweep_job_tmp([self.base], at_start=False), [])
        self.assertTrue(job.is_dir())


@contextlib.contextmanager
def _tmpdir():
    import tempfile

    path = tempfile.mkdtemp(prefix="gonk-tmp-test-")
    try:
        yield path
    finally:
        worker.remove_tree(Path(path))


if __name__ == "__main__":
    unittest.main()

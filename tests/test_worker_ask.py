"""Questions (ledger item 5264): the loop parks an item whose agent asked a person, frees its
slot, keeps its claim at its epoch, and resumes the same session with the answer. Against the
in-memory ledger, which answers `comment asks=true` and `note answers=` as ikigai-ledger's main
does (docs/design/question.md there); no live ledger is written to."""

from __future__ import annotations

import contextlib
import io
import unittest

from support import ROOT
from worker_support import DISPATCHER, FakeLedger, Rig, git, worker

FIXTURES = ROOT / "tests" / "fixtures" / "sessions"
SESSION = "0b5e1c2d-3f40-4a5b-8c6d-7e8f9a0b1c2d"  # the session in claude-result.json


class Asking(unittest.TestCase):
    def setUp(self):
        self.ledger = FakeLedger(epochs=True)
        self.rig = Rig(self)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.rig.harness = "claude"
        self.rig.agent_flags = [
            "--emit", str(FIXTURES / "claude-result.json"), "--ask", "Which scope: A or B?"
        ]
        self.n = self.ledger.file("Fix the widget", ["worker:w1", "repo:lib"])

    def worker(self, asks: bool = True):
        self.rig.configure(asks="true" if asks else "false")
        return self.rig.worker(self.ledger)

    def keep_session(self):
        """Claude Code still has the session's transcript in this account's home."""
        d = self.rig.home / ".claude" / "projects" / "-some-dir"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{SESSION}.jsonl").write_text("{}\n")

    def park(self):
        outcome = self.worker().run_once()
        self.assertEqual(outcome.code, worker.PARKED, outcome.summary)
        return outcome

    def handed_back(self) -> str:
        item = self.ledger.items[self.n]
        self.assertIsNone(item["claim"])
        return item["comments"][-1]["text"]

    def test_an_ask_parks_with_the_claim_held_the_slot_free_and_the_branch_pushed(self):
        self.park()
        item = self.ledger.items[self.n]
        self.assertEqual(item["claim"]["holder"], "w1")
        self.assertEqual(item["claim"]["epoch"], 1)
        [ask] = [c for c, _ in self.ledger.calls if "asks=true" in c]
        self.assertIn("epoch=1", ask)
        self.assertEqual(item["questions"][0]["state"], "waiting")
        [branch] = [b for b in self.rig.branches() if b.startswith("worker/")]
        files = git("ls-tree", "--name-only", branch, cwd=self.rig.origin).split()
        self.assertIn("UNFINISHED.txt", files)  # the unfinished work is on the remote
        self.assertFalse(list((self.rig.home / "work" / "lib").glob("item-*/")))  # slot free
        self.assertEqual(self.rig.gh().get("prs", []), [])  # no pull request for a parked branch
        # the slot is free: the loop takes other work while it waits
        other = self.ledger.file("Another", ["worker:w1", "repo:other"])
        self.rig.agent_flags = ["--emit", str(FIXTURES / "claude-result.json")]
        self.rig.configure(asks="true")
        outcome = self.rig.worker(self.ledger).run_once()
        self.assertEqual(outcome.number, other, outcome.summary)

    def test_a_waiting_question_is_not_resumed(self):
        self.park()
        outcome = self.worker().run_once()
        self.assertNotEqual(outcome.number, self.n)

    def test_an_answer_resumes_the_same_session_after_a_restart(self):
        self.park()
        self.keep_session()
        self.ledger.answer_question(self.n, "Scope A only.")
        outcome = self.worker().run_once()  # a new Worker: the loop was restarted
        self.assertEqual(outcome.number, self.n)
        self.assertEqual(outcome.code, worker.HANDED_BACK, outcome.summary)
        prompt = self.rig.prompt(self.n)
        self.assertIn("The answer to your question (a dispatch note)", prompt)
        self.assertIn(f"by {DISPATCHER}", prompt)
        self.assertIn("Scope A only.", prompt)
        self.assertNotIn("fresh one", prompt)
        self.assertLess(prompt.index("dispatch note"), prompt.index("# Fix the widget"))
        log = next((self.rig.home / "work" / "lib").glob(f"item-{self.n}.log")).read_text()
        self.assertTrue(log)  # the run happened, on the same branch
        renewals = [c for c, _ in self.ledger.calls if "renew=true" in c]
        self.assertIn("epoch=1", renewals[0])

    def test_the_resume_passes_the_session_to_claude(self):
        self.park()
        self.keep_session()
        self.ledger.answer_question(self.n, "Scope A only.")
        w = self.worker()
        seen = []
        real = worker.subprocess.Popen

        def spy(argv, **kw):
            seen.append(argv)
            return real(argv, **kw)

        worker.subprocess.Popen = spy
        self.addCleanup(setattr, worker.subprocess, "Popen", real)
        w.run_once()
        self.assertIn("--resume", seen[-1])
        self.assertEqual(seen[-1][seen[-1].index("--resume") + 1], SESSION)

    def test_a_lost_session_starts_fresh_with_the_question_and_the_answer(self):
        self.park()
        self.ledger.answer_question(self.n, "Scope B.")
        outcome = self.worker().run_once()
        self.assertEqual(outcome.number, self.n, outcome.summary)
        prompt = self.rig.prompt(self.n)
        self.assertIn("fresh one", prompt)
        self.assertIn("Which scope: A or B?", prompt)
        self.assertIn("Scope B.", prompt)

    def test_a_withdrawn_or_ended_question_is_dropped(self):
        for state in ("withdrawn", "ended"):
            with self.subTest(state=state):
                self.park()
                self.ledger.end_question(self.n, state)
                outcome = self.worker().run_once()
                self.assertNotEqual(outcome.number, self.n)
                self.assertEqual(self.rig.worker(self.ledger).parked.all("acme"), [])
                self.ledger.items[self.n]["claim"] = None
                self.ledger.items[self.n]["questions"] = []
                self.ledger.items[self.n]["status"] = "open"
                worker.Attempts(self.rig.worker(self.ledger).wc.loop_dir).forget("acme", self.n)

    def test_asking_off_hands_back_saying_why(self):
        outcome = self.worker(asks=False).run_once()
        self.assertEqual(outcome.code, worker.NOT_HANDED_BACK)
        text = self.handed_back()
        self.assertIn("asking is off", text)
        self.assertIn("Which scope: A or B?", text)

    def test_a_host_without_asks_hands_back_saying_why(self):
        self.ledger.no_asks = True
        self.worker().run_once()
        self.assertIn("Meta does not name `asks`", self.handed_back())
        self.assertFalse([c for c, _ in self.ledger.calls if "asks=true" in c])

    def test_a_refused_ask_hands_back_saying_why(self):
        self.ledger.refuse_asks = True
        self.worker().run_once()
        self.assertIn("the ledger refused it", self.handed_back())

    def test_a_failed_push_hands_back_saying_why(self):
        hooks = self.rig.origin / "hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "pre-receive"
        hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
        hook.chmod(0o755)
        self.worker().run_once()
        self.assertIn("`git push`", self.handed_back())
        self.assertFalse([c for c, _ in self.ledger.calls if "asks=true" in c])

    def test_an_item_awaiting_a_person_is_skipped_by_every_other_worker(self):
        self.park()
        item = self.ledger.items[self.n]
        why = self.worker().why_not(item, worker.gonk.iso_now(), {})
        self.assertIn("awaiting a person's answer", why)

    def test_the_rule_on_asking_is_said_only_when_asking_is_on(self):
        self.rig.agent_flags = ["--emit", str(FIXTURES / "claude-result.json")]
        self.worker(asks=False).run_once()
        self.assertNotIn("You may ask ONE question", self.rig.prompt(self.n))
        n = self.ledger.file("Fix the other", ["worker:w1", "repo:other"])
        self.worker(asks=True).run_once()
        self.assertIn("scope, risk, or a contradiction in the brief", self.rig.prompt(n))


if __name__ == "__main__":
    unittest.main()

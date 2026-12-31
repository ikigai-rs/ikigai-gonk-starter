"""The worker loop reads its item's dispatch notes while the agent runs (checkpoint design,
build item 5: docs/design/checkpoints.md in ikigai-ledger). A router's `checkpoint and release`
note ends the run the normal way, and the loop acknowledges it; every other note, and every
comment, is left for the next brief. Hermetic, as tests/test_worker_loop.py: an in-memory
ledger with epochs, a scratch origin, the stub gh and the fake agent.
"""

from __future__ import annotations

import contextlib
import io
import threading
import time
import unittest

from worker_support import DISPATCHER, FakeLedger, Rig, worker

MOVE = "checkpoint and release: moving this to a machine with the wasm target"


class TheNoteReader(unittest.TestCase):
    def setUp(self):
        self.ledger = FakeLedger(epochs=True)
        self.rig = Rig(self)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def run_with_note(self, n: int, text: str, author: str = DISPATCHER, sleep: str = "60"):
        """Run one item; once the agent is running, the dispatcher sends `text` as a note to
        its claim. The outcome, the note's IRI and how long the run took."""
        self.rig.agent_flags = ["--sleep", sleep]
        sent: list[str] = []

        def send():
            while not (self.rig.record / f"started-{n}").exists():
                time.sleep(0.05)
            sent.append(self.ledger.send_note(n, text, author=author))

        thread = threading.Thread(target=send)
        thread.start()
        started = time.monotonic()
        self.rig.configure()
        outcome = self.rig.worker(self.ledger).run_once()
        thread.join()
        return outcome, sent[0], time.monotonic() - started

    def acks_of(self, n: int) -> list[str]:
        return [a for c in self.ledger.items[n]["comments"] for a in c.get("acks", [])]

    def test_a_checkpoint_and_release_note_mid_run_ends_the_run_and_is_acknowledged(self):
        n = self.ledger.file("Fix the wasm lint", ["worker:w1", "repo:lib"])
        outcome, note, took = self.run_with_note(n, MOVE)
        self.assertEqual(outcome.code, worker.NOT_HANDED_BACK, outcome.summary)
        self.assertLess(took, 30, "the agent was not stopped")
        self.assertFalse((self.rig.record / f"finished-{n}").exists())
        # The loop acknowledged the note, at the claim's epoch, before it released.
        self.assertEqual(self.acks_of(n), [note])
        acks = [(c, s) for c, s in self.ledger.calls if "acks=" in c]
        self.assertEqual(len(acks), 1, acks)
        self.assertIn(f"acks={note}", acks[0][0])
        self.assertIn("epoch=1", acks[0][0])
        # The run ended the normal way: one note saying why, and the claim released.
        item = self.ledger.items[n]
        self.assertIsNone(item["claim"])
        self.assertEqual(item["status"], "open")
        mine = [
            c["text"]
            for c in item["comments"]
            if c.get("kind") != "note" and c["text"].startswith("gonk worker `w1` stopped")
        ]
        self.assertEqual(len(mine), 1, mine)
        self.assertIn(f"the dispatcher's note {note} asked it to checkpoint and release", mine[0])
        self.assertIn("worktree is kept", mine[0])
        # The note's words are another's: the loop names the note and never repeats them.
        for comment in item["comments"]:
            if comment.get("kind") != "note":
                self.assertNotIn("wasm target", comment["text"])
        ack_at = next(i for i, (c, _) in enumerate(self.ledger.calls) if "acks=" in c)
        release_at = next(i for i, (c, _) in enumerate(self.ledger.calls) if c.startswith("delete"))
        self.assertLess(ack_at, release_at)

    def test_a_note_from_someone_who_is_not_a_router_does_not_end_the_run(self):
        n = self.ledger.file("Keep going", ["worker:w1", "repo:lib"])
        outcome, _, _ = self.run_with_note(n, MOVE, author="urn:iki:other:principal", sleep="3")
        self.assertEqual(outcome.code, worker.HANDED_BACK, outcome.summary)
        self.assertTrue((self.rig.record / f"finished-{n}").exists())
        self.assertEqual(self.acks_of(n), [])

    def test_any_other_note_is_left_for_the_next_brief_and_not_acknowledged(self):
        n = self.ledger.file("Keep going", ["worker:w1", "repo:lib"])
        outcome, _, _ = self.run_with_note(n, "please also update the changelog", sleep="3")
        self.assertEqual(outcome.code, worker.HANDED_BACK, outcome.summary)
        self.assertEqual(self.acks_of(n), [])
        reads = [c for c, _ in self.ledger.calls if c.endswith(":notes as=application/json")]
        self.assertGreaterEqual(len(reads), 1)
        # Read once when the count moved, not again at every renewal while it stands.
        later = [c for c, _ in self.ledger.calls if ":notes after=" in c]
        self.assertEqual(later, [])

    def test_an_older_host_is_never_asked_for_notes(self):
        self.ledger.no_notes = True
        n = self.ledger.file("Old host", ["worker:w1", "repo:lib"])
        outcome, _, _ = self.run_with_note(n, MOVE, sleep="3")
        self.assertEqual(outcome.code, worker.HANDED_BACK, outcome.summary)
        self.assertFalse([c for c, _ in self.ledger.calls if ":notes" in c])


class WhatTheLoopReads(unittest.TestCase):
    NOTE = {
        "id": "urn:iki:ledger:acme:comment:9",
        "author": DISPATCHER,
        "text": MOVE,
        "kind": "note",
        "to": {"holder": "w1"},
        "epoch": 2,
        "grant": "urn:cap:ledger:close:acme",
    }

    def test_the_renewal_count(self):
        said = "acme#1 renewed by w1 at epoch 2 until x, 1 unread note"
        self.assertEqual(worker.unread_notes(said), 1)
        self.assertEqual(worker.unread_notes("acme#1 renewed by w1 until x, 3 unread notes\n"), 3)
        self.assertEqual(worker.unread_notes("acme#1 renewed by w1 until x"), 0)

    def test_a_note_is_known_by_its_record_never_by_its_words_alone(self):
        def ok(**change):
            return worker.release_note({**self.NOTE, **change}, "w1", 2, [DISPATCHER])

        self.assertTrue(ok())
        self.assertTrue(ok(text="Checkpoint and release."))
        self.assertFalse(ok(kind="comment"), "an ordinary comment saying the words")
        self.assertFalse(ok(grant=None), "no grant recorded")
        self.assertFalse(ok(epoch=1), "a note to an earlier claim")
        self.assertFalse(ok(to={"holder": "w2"}), "a note to another holder")
        self.assertFalse(ok(author="urn:iki:other"), "not a router")
        self.assertFalse(ok(text="do not checkpoint and release"))
        self.assertFalse(ok(text="please stop"))


if __name__ == "__main__":
    unittest.main()

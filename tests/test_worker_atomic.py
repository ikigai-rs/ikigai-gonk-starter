"""Worker state files remain readable while they are replaced."""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from worker_support import worker


class AtomicState(unittest.TestCase):
    def test_readers_never_see_partial_attempts_or_notices(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            attempts, notices = worker.Attempts(state), worker.Notices(state)
            attempts.record("ledger", 1, "initial")
            notices.record_status("initial")
            started = threading.Event()
            errors = []

            def write():
                started.set()
                try:
                    for i in range(1000):
                        attempts.record("ledger", 1, str(i) * 200)
                        notices.record_status(str(i) * 200)
                except Exception as error:
                    errors.append(str(error))

            thread = threading.Thread(target=write)
            thread.start()
            started.wait()
            reads = 0
            try:
                while thread.is_alive():
                    for path in (attempts.path, notices.path):
                        try:
                            doc = json.loads(path.read_text(encoding="utf-8"))
                            self.assertIsInstance(doc, dict)
                            reads += 1
                        except (ValueError, OSError) as error:
                            errors.append(str(error))
                            break
                    if errors:
                        break
            finally:
                thread.join()
            self.assertFalse(errors, errors[:1])
            self.assertGreater(reads, 0)

    def test_failed_replace_keeps_old_text_and_cleans_up(self):
        from unittest.mock import patch

        from worker_atomic import write_atomically

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            write_atomically(path, '{"old": true}\n')
            with patch("worker_atomic.os.replace", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    write_atomically(path, '{"new": true}\n')
            self.assertEqual(json.loads(path.read_text()), {"old": True})
            self.assertEqual(list(path.parent.iterdir()), [path])

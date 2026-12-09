"""Run guarded closes against a gh executable on PATH and a recording ledger."""

from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

from support import FakeIkigai, ok, scratch_repo
from test_gonk import run, wire

REPO = "repos/ikigai-rs/fixture"
PULL = "https://github.com/ikigai-rs/fixture/pull/8"
RUN = "https://github.com/ikigai-rs/fixture/actions/runs/5"
OTHER = "https://example.test/proof?x=1&y=2"
MERGE = "a" * 40
HEAD = "b" * 40
AUTH = ["auth", "status", "--hostname", "github.com"]
GET = ["api", "--hostname", "github.com", "--method", "GET"]


def check(name="tests", conclusion="success", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


class CloseEvidence(unittest.TestCase):
    def setUp(self):
        self.repo = scratch_repo(self)
        wire(self.repo)
        self.bin = self.repo / "bin"
        self.bin.mkdir()
        self.fake = FakeIkigai([(":close", ok("closed")), (":alias:", ok())])
        self.stub = self.bin / "gh"
        self.stub.write_text(
            f"#!{sys.executable}\n"
            """import json, sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
with (root / "calls").open("a") as out:
    print(json.dumps(args), file=out)
for expected, response in json.loads((root / "answers.json").read_text()):
    if args == expected:
        if isinstance(response, str):
            print(response, file=sys.stderr)
            sys.exit(1)
        print(json.dumps(response))
        sys.exit(0)
raise SystemExit("Unexpected gh call")
"""
        )
        self.stub.chmod(0o755)
        self.answers = [(AUTH, {})]

    def api(self, endpoint, response, *, paginate=False):
        argv = [*GET, f"{REPO}/{endpoint}"]
        if paginate:
            argv += ["--paginate", "--slurp"]
        self.answers.append((argv, response))

    def pr(self, *, merged=True):
        self.api(
            "pulls/8",
            {
                "state": "closed" if merged else "open",
                "merged": merged,
                "merge_commit_sha": MERGE,
                "head": {"sha": HEAD},
            },
        )

    def commit(self, sha, *pages, statuses=0, state="pending"):
        self.api(
            f"commits/{sha}/check-runs?per_page=100",
            [{"check_runs": page} for page in pages],
            paginate=True,
        )
        self.api(f"commits/{sha}/status", {"state": state, "total_count": statuses})

    def close(self, *evidence, flags=("--require-green",)):
        (self.bin / "answers.json").write_text(json.dumps(self.answers))
        argv = ["close", "12", *flags]
        for iri in evidence:
            argv += ["--evidence", iri]
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            return run(self.repo, argv, self.fake)

    def calls(self):
        path = self.bin / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_refused(self, result, *messages):
        code, _, err = result
        self.assertNotEqual(code, 0)
        self.assertEqual(self.fake.calls, [])
        for message in messages:
            self.assertIn(message, err)
        return err

    def default_on(self, value="true"):
        with (self.repo / ".gonk" / "gonk.toml").open("a") as config:
            config.write(f"close_require_green = {value}\n")

    def test_merged_pull_with_success_and_skipped_checks_closes(self):
        self.pr()
        self.commit(MERGE, [check(), check("optional", "skipped")])
        code, out, err = self.close(PULL)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Checked evidence {PULL} and found that the pull request is merged", out)
        self.assertIn(f' evidence="{PULL}"', self.fake.calls[0][0])
        self.assertEqual(self.calls(), [argv for argv, _ in self.answers])

    def test_head_checks_are_used_if_merge_has_none(self):
        self.pr()
        self.commit(MERGE, [])
        self.commit(HEAD, [check()])
        code, out, _ = self.close(PULL + "/checks?tab=x#summary")
        self.assertEqual(code, 0)
        self.assertIn("head commit checks passed", out)

    def test_open_pull_refuses_without_requesting_checks(self):
        self.pr(merged=False)
        self.assert_refused(self.close(PULL), f"{PULL} because the pull request is not merged")
        self.assertEqual(self.calls(), [argv for argv, _ in self.answers])

    def test_failed_check_on_second_page_refuses_without_falling_back(self):
        self.pr()
        self.commit(MERGE, [check()], [check("lint", "failure")])
        err = self.assert_refused(self.close(PULL), PULL, "check 'lint' reported failure")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertTrue(err.endswith(".\n"))
        self.assertEqual(self.calls(), [argv for argv, _ in self.answers])

    def test_pending_check_and_failed_commit_status_refuse(self):
        self.pr()
        self.commit(MERGE, [check("lint\x1b", None, "in_progress")], statuses=1, state="failure")
        err = self.assert_refused(
            self.close(PULL), PULL, "reported in progress", "combined commit status was failure"
        )
        self.assertNotIn("\x1b", err)

    def test_no_checks_on_either_commit_refuses(self):
        self.pr()
        self.commit(MERGE, [])
        self.commit(HEAD, [])
        self.assert_refused(self.close(PULL), PULL, "its commits had no checks")

    def test_failed_run_and_open_pull_both_named_without_a_write(self):
        self.pr(merged=False)
        self.api("actions/runs/5", {"status": "completed", "conclusion": "failure"})
        err = self.assert_refused(
            self.close(PULL, RUN), PULL, f"{RUN} because the workflow run reported failure."
        )
        self.assertEqual(len(err.splitlines()), 2)

    def test_successful_run_attempt_and_unchecked_url(self):
        self.api("actions/runs/5/attempts/2", {"status": "completed", "conclusion": "success"})
        attempt = f"{RUN}/attempts/2"
        code, out, err = self.close(attempt, OTHER)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Checked evidence {attempt}", out)
        self.assertIn(f"Evidence {OTHER} was not checked by the GitHub gate.", out)

    def test_only_unchecked_evidence_does_not_need_gh(self):
        self.stub.unlink()
        code, out, _ = self.close(OTHER)
        self.assertEqual(code, 0)
        self.assertIn(f"Evidence {OTHER} was not checked", out)

    def test_missing_gh_refuses_supported_evidence(self):
        self.stub.unlink()
        self.assert_refused(self.close(PULL), PULL, "gh is missing", "https://cli.github.com/")

    def test_gh_without_sign_in_refuses_without_printing_its_output(self):
        self.answers = [(AUTH, "do not print credentials")]
        err = self.assert_refused(self.close(RUN), RUN, "gh is not signed in")
        self.assertNotIn("do not print credentials", err)

    def test_api_failure_refuses_without_printing_raw_output(self):
        self.api("pulls/8", "private debug output (HTTP 403)")
        err = self.assert_refused(self.close(PULL), PULL, "GitHub could not be read (HTTP 403)")
        self.assertNotIn("private debug output", err)

    def test_malformed_checks_refuse_instead_of_falling_back(self):
        self.pr()
        self.api(f"commits/{MERGE}/check-runs?per_page=100", [{}], paginate=True)
        self.assert_refused(self.close(PULL), PULL, "did not return a check run list")

    def test_operator_checks_each_receive_number_and_all_iris_without_a_shell(self):
        script = self.repo / "verify proof.py"
        script.write_text(
            "import sys\nfrom pathlib import Path\n"
            f"assert sys.argv[2:] == [';', '12', {PULL!r}, {OTHER!r}]\n"
            "with Path(sys.argv[1]).open('a') as out:\n    print('checked', file=out)\n"
        )
        log = self.repo / "operator.log"
        command = f'"{sys.executable}" "{script}" "{log}" ";"'
        code, _, err = self.close(
            PULL, OTHER, flags=("--require-check", command, "--require-check", command)
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(log.read_text(), "checked\nchecked\n")
        self.assertEqual(self.calls(), [])
        self.assertTrue(self.fake.calls)

    def test_operator_failure_shows_output_and_refuses_independently_of_github(self):
        script = self.repo / "reject.py"
        script.write_text(
            "import sys\nprint('manifest version is absent', file=sys.stderr)\nsys.exit(7)\n"
        )
        command = f'"{sys.executable}" "{script}"'
        self.assert_refused(
            self.close(OTHER, flags=("--require-check", command)),
            OTHER,
            "operator check 1 exited with status 7.",
            "manifest version is absent",
        )

    def test_default_on_refuses_failed_run(self):
        self.default_on()
        self.api("actions/runs/5", {"conclusion": "failure"})
        self.assert_refused(self.close(RUN, flags=()), RUN, "reported failure")

    def test_override_of_config_needs_nonblank_note(self):
        self.default_on()
        for flags in [("--no-require-green",), ("--no-require-green", "--note", "  ")]:
            with self.subTest(flags=flags):
                self.assert_refused(self.close(RUN, flags=flags), "--no-require-green needs --note")
        self.assertEqual(self.calls(), [])

    def test_noted_override_records_reason_without_reading_github(self):
        self.default_on()
        note = "Confirmed evidence independently."
        code, _, err = self.close(RUN, flags=("--no-require-green", "--note", note))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.fake.calls[0][1], f"Evidence: {RUN}\n\n{note}")

    def test_non_boolean_default_refuses(self):
        self.default_on('"yes"')
        self.assert_refused(self.close(RUN, flags=()), "close_require_green to be a boolean")

    def test_no_flag_or_config_keeps_close_unchecked(self):
        code, out, err = self.close(PULL, flags=())
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("Checked evidence", out)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()

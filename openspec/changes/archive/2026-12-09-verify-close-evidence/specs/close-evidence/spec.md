## ADDED Requirements

### Requirement: Verified close evidence

The close CLI MUST offer an opt-in GitHub gate. It MUST use read-only calls through authenticated
`gh` and refuse if verification cannot be performed for a supported URL. A pull request MUST
be merged and have one or more checks or commit statuses, all completed with success or skipped,
on its head commit or, if that has no checks or statuses, its merge commit. A workflow run MUST
have a success conclusion. Other evidence MUST be identified as unchecked by the GitHub gate.

The CLI MUST run each requested operator command directly, without a shell, with the numeric
item and all supplied evidence IRIs as arguments. A failing check MUST prevent all ledger writes.
Verification MUST use only the evidence supplied on the command line.

Without opt-in or operator checks, close MUST retain its existing behavior. Bypassing a
repository's configured GitHub gate MUST require a nonblank note recorded by the close.

#### Scenario: Mixed evidence with one failure

- **WHEN** a dispatcher requires green and supplies a merged PR with successful checks and a failed run
- **THEN** the CLI identifies the failed run and does not write a close

#### Scenario: Explicit bypass

- **WHEN** the repository defaults to requiring green and a dispatcher disables the check with a note
- **THEN** the CLI records that note in the close

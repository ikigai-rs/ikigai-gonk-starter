# Worker run time

## Purpose
Give agents and dispatchers the time available for each run.

Artifacts: none

Implemented in repository tooling (`tools/worker.py`).

## Requirements

### Requirement: Run times in the brief
Change and review briefs MUST give the UTC start and deadline at launch beside the run budget.
They MUST tell the agent to run `date -u` before skipping work for lack of time and before
hand-back, to continue with the next request while more than a quarter remains, and to keep
going through slow tests or builds.

#### Scenario: A claim has ten seconds left
- **WHEN** an agent resumes at 12:00:00 UTC with ten seconds left under the claim cap
- **THEN** its brief gives that start and a deadline of 12:00:10 UTC for a ten-second run

### Requirement: Time used on incomplete work
The hand-back MUST state elapsed time against the run budget only when the deliverables
include Skipped or Partial and the run used less than half its budget. This MUST NOT
refuse the hand-back or start another run.

#### Scenario: An early hand-back
- **WHEN** a run skips a step and uses five of its 45 minutes
- **THEN** the dispatcher sees "It used 5 of its 45 minutes." beside the counts

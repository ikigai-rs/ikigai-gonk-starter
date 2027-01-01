# Changelog

What changed for those who run this starter: its tools, its worker and its rules. Newest first.
A worker runs the `tools/worker.py` of its own checkout, so an entry says which commit a worker
needs to run to get it.

## Unreleased: a fresh clone per item, and no hooks in the worker's git

- **Each work item starts from a fresh full clone** (ledger item 5705). `tools/worker.py` no
  longer keeps one `<work_root>/<repo>/.source` clone per repository and adds a worktree from
  it: each item gets its own clone of the configured remote, on a new branch from
  `origin/<base>` (a review job's at the commit it names, fetched by sha when no branch
  reaches it). No worktree, no shared object store, no `--reference`, no partial clone, so a
  hook, a fetch setting or a moved remote branch one agent leaves in its `.git` never reaches
  the next item. A kept clone is removed without running git in it, and its branch is read
  from its `HEAD` file.
- **The loop's own git runs no hooks.** Every git command the loop runs goes through one
  helper that adds `-c core.hooksPath=/dev/null -c core.fsmonitor=false` and sets
  `GIT_TERMINAL_PROMPT=0`, the reading of `core.excludesFile` included.
- **The cost:** a full clone takes longer and more disk than a worktree of a kept clone. On
  2027-01-01, from GitHub: `ikigai-core` 1.9 s and 15 MB against 0.6 s and 9 MB,
  `ikigai-tutorial` 1.5 s and 18 MB against 0.7 s and 9 MB, `ikigai-gonk` 2.7 s and 38 MB
  against 0.7 s and 21 MB. Builds (`target/`) dwarf either.
- **Upgrading:** an operator pulls and restarts the worker, nothing else. An existing
  `.source` is never fetched or used again. A worktree an older version kept from it is
  removed through it once, as the prune and reclaim rules already say, with its local branch;
  a parked item from an older version comes back at the same path, in a fresh clone of its
  pushed branch. Nothing deletes `.source`: once `git -C .source worktree list` lists only
  itself and it holds no unpushed commit or stash, the operator may delete it
  (`worker/README.md`, "Upgrading from `.source`").

## Unreleased: the dispatcher's notes first in a brief

- **A worker's brief keeps the dispatcher's notes before it makes room for other comments**
  (ledger item 5706). Before, only the newest dispatch's notes were sure to be kept; an older
  note by the dispatcher (say, "do not touch this file") shared one budget with everyone's
  comments, and four 2,000-character comments by others, or 20 short ones, pushed it out. Now
  every note by a router is chosen first, newest first, within its own budget of 10 notes and
  32,000 characters; the newest dispatch's note and the one just before it are always kept
  whole, as before. Comments by others fill only what is left of the 20 comments and 8,000
  characters, and never displace a note. The old `[... earlier comments truncated ...]` line is
  replaced by two sentences: one saying how many comments by others were left out, and one,
  with the dispatcher's notes, saying how many notes were left out and to read them on the
  item. Authors are quoted cut at 120 characters and times at 40, and the whole section is at
  most 144,080 characters (`MAX_BRIEF_SECTION`).
- **What an operator does:** pull this commit on each worker machine and restart the worker
  loop (`tools/worker.py`). The brief is built fresh for each item, so nothing an older version
  left needs changing: kept worktrees, logs and state files are read as before, and an item
  already running keeps the brief it started with until its next run.

## Unreleased: worker state writes

- **Keep worker state readable during writes** (ledger item 5528). Attempts and notices now
  replace their JSON files atomically, including when created; concurrent loops must use
  distinct `worker-<name>.toml` names so their records do not overwrite one another. Update
  and restart each loop; existing state files need no migration.

## Unreleased: dispatch notes mid-run

- **The worker loop reads its item's dispatch notes while the agent runs** (ledger item 5460,
  build item 5 of the checkpoint design in ikigai-ledger's `docs/design/checkpoints.md`). When a
  renewal's answer ends `, N unread note(s)` with a count that moved, the heartbeat reads
  `item:{id}:notes` (with `after=` the newest it read). A note it acts on is a `kind: note`
  entry with a recorded grant, addressed to this holder at this claim's epoch, by a router in
  `routers`, whose text starts `checkpoint and release`. The loop acknowledges it
  (`comment acks=<note> epoch=<n>`), stops the agent, and ends the run as a stop does: one
  comment naming the note by its IRI (never repeating its words), then the release. Every other
  note is left unacknowledged and unread by the loop; its words reach the agent only in a later
  brief, quoted under its author. A host older than dispatch notes says no count, and is never
  asked for notes. Run this commit's `tools/worker.py` to get it.

## Unreleased: worker run times

- **Each run gets a UTC start and deadline** (ledger item 5491). Change and review briefs
  tell agents to check `date -u` before skipping work for lack of time and before handing
  back. A resumed run shows only the time available under the claim cap. When a run uses
  less than half its budget and reports Skipped or Partial work, the dispatcher sees how
  much time it used beside the counts.

## Unreleased: questions

- The worker loop parks an item whose agent asked a person a question (ledger item 5264): the
  agent writes `<item>.question`; the loop checks that the host's `comment` Meta names `asks`
  and `note` names `answers`, commits and pushes the unfinished work, posts the question with
  `comment asks=true epoch=<n>`, keeps the claim, stops renewing and frees its slot. The record
  (`.gonk/state/worker/parked/`) survives a restart. When every question is answered it renews
  at the epoch first, checks the branch out where it ran, and resumes the Claude Code session
  with the answer as a dispatch note (fresh, with question and answer, when the session is
  gone). A withdrawn or ended question drops the record. Off until `asks = true`.
- Questions, reworked (ledger item 5264, PR 114): the record is saved "asking" before the post
  and settled from the item after a stop; the question's state is read from its own entry in
  `comments` (`kind: question`, `state`), and its IRI from the parentheses of the ledger's answer;
  the Meta check reads `ik:inputName "asks"`/`"answers"` in the Turtle, not the bare word; a
  wrapper is never given `--resume`; only a Conflict drops a record on resume; a busy repository
  no longer stops the loop; the branch is written under the question; a resumed run gets at most
  what is left of `claim_budget`; the answer is fenced so it cannot close its block; `run --once`
  exits 5 for a parked item.

## Unreleased (patch)

Additive: nothing that worked before changes.

- **Keep reject notes with their redispatch** (ledger item 4805). A worker running this
  version carries the trusted comment immediately before the newest dispatch whole, including
  a maximum-length reject note alongside a custom dispatch note. Update and restart workers:
  a new dispatcher paired with an older worker can still lose long notes; keep reject notes to
  7,800 characters with that mixed pair.

- **A temporary directory per job** (ledger item 5355). A worker posted another job's pull
  request description, left as `/tmp/body.md`. Each job now runs with a directory of its own
  (mode 700, outside the worktree, `gonk-<item>-p<loop pid>-<random>`) as `TMPDIR`, `TMP` and
  `TEMP` (and `{tmpdir}` in a command), removed when the job ends however it ends; a loop
  removes, when it starts, those whose loop no longer runs. A per-account temporary directory
  too long to leave room for a Unix socket (macOS's) gives way to `/tmp`. The brief says to
  write temporary files there, to name `ledger #<N>` in the description and to read it back
  after posting; the hand-back adds an `Item check:` line when the description does not name
  the item. Nothing already in `/tmp` is touched: `worker/README.md`, "Temporary files", has
  the command that lists those files. Upgrade: restart each loop on this commit or later; no
  configuration changes.

- **Read Deliverables tables without outer pipes** (ledger item 5231). The worker
  recognizes a header followed by a delimiter row, including escaped pipes, and still
  skips fenced examples and reads only the first table. The brief shows the preferred
  leading and trailing pipes.

- **Separate repository reach from tool selection** (ledger item 4917). Harness vocabulary
  0.6.1 adds `harness:rootShape` for a pack or member’s repository reach;
  `harness:appliesTo` remains the tool name for hook rules and controls. Consumers using
  `appliesTo` for a pack shape can move to `rootShape`.

- **Verify close evidence before writing to the ledger** (ledger item 4829). Dispatchers
  can use `close --require-green` to verify merged PRs and successful Actions runs through
  read-only GitHub CLI calls, and repeat `--require-check` for their own commands.
  Repositories can set `close_require_green = true` in `.gonk/gonk.toml` and require a
  recorded note for an explicit bypass.

- **A `## Deliverables` table in every pull request** (ledger item 4760). The worker brief
  (rule 5) and `AGENTS.md` (section 4) ask for a `Deliverable | Result | Evidence` table, one
  row per step, deliverable or test the item asks for, each Done, Partial, Skipped or Not
  applicable, with Skipped and Partial rows saying why.
- **The hand-back says what was skipped.** The worker reads the pull request's description
  and puts one line after `Evidence:`: `Deliverables: missing`, `Deliverables: 2 skipped,
  1 partial of 6`, or `Deliverables: 6 rows, each Done or Not applicable`, and `Deliverables:
  not read` when the pull requests could not be listed. It reads the first table under a
  heading starting `## Deliverables` (the same rule as `gonk.py file`'s hint, so `## Deliverables
  (item 1)` counts), stops at that table's end, and skips fenced lines. It never refuses a
  hand-back.
- **`gonk.py file` hints at a Deliverables list** when the body has no `## Deliverables`
  heading. It files as before.

Workers get it by running `tools/worker.py` from the commit that merges this entry on `main`
(or any later one): pull, then restart the loop.

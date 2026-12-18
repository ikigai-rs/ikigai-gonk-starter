# Changelog

What changed for those who run this starter: its tools, its worker and its rules. Newest first.
A worker runs the `tools/worker.py` of its own checkout, so an entry says which commit a worker
needs to run to get it.

## Unreleased (patch)

Additive: nothing that worked before changes.

- **Keep reject notes with their redispatch** (ledger item 4805). A worker running this
  version carries the trusted comment immediately before the newest dispatch whole, including
  a maximum-length reject note alongside a custom dispatch note. Update and restart workers:
  a new dispatcher paired with an older worker can still lose long notes; keep reject notes to
  7,800 characters with that mixed pair.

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

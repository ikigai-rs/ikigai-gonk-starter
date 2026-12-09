## 5. Report with evidence; the dispatcher closes

Finished work is reported with the evidence that it is done: the pull request's URL, or the
reproduction that shows it is not a defect. `report` and `close` both refuse without
`--evidence <URL>`, and both record it as a comment, so a later reader can check it. The
dispatcher closes the item only after checking that evidence (the pull request merged, with
green CI); a close is the dispatcher's statement that the evidence holds, not the worker's.
For GitHub evidence, the dispatcher can use `close --require-green` to check the merge
and CI before the ledger write. Verify links it names as unchecked yourself, or supply
`--require-check` for a rule the tool cannot know. If `.gonk/gonk.toml` sets
`close_require_green = true`, bypassing it requires `--no-require-green --note "reason"`,
which leaves the reason on the close.
A rejection says why and where the item goes next: `reject` refuses without `--note`, so the
next holder is not left guessing, and without `--redispatch` (dispatch it again) or `--park` (take
its `worker:` labels off), because a reject alone leaves it skipped by the worker that handed it back.

# Verify close evidence on request

## Why

The ledger checks the shape of evidence, not whether CI passed. Dispatchers need an optional
read-only check before the close is written, under their existing ledger identity.

## What changes

Add a GitHub evidence gate and operator-defined checks to the close CLI. Keep the default
behavior for repositories that do not opt in, and record the reason for bypassing a configured gate.

## Impact

Artifacts: none

Repository tooling in `tools/`, dispatcher documentation and tests.

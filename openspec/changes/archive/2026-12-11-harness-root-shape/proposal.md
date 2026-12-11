## Why

Repository reach and hook tool selection need distinct properties to avoid inferring that a pack is a hook rule.

## What changes

Define `harness:rootShape` for repository reach while preserving `harness:appliesTo` for tool names. Permit reach shapes on guides and controls.

## Impact

Artifacts: none

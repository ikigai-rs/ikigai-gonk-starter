## Purpose

Artifacts: none

Define the public harness vocabulary’s repository reach and tool selection properties.

## Requirements

### Requirement: Distinct repository reach and tool selection

The harness vocabulary MUST define `harness:rootShape` without a domain and with range `sh:NodeShape` for the repository reach of a pack, guide, control or incident. A member may narrow its pack's reach. `harness:appliesTo` MUST retain its hook-rule domain and string range for tool names.

#### Scenario: A guide or control narrows a pack's reach

- **WHEN** a guide or control has an IRI-valued `harness:rootShape`
- **THEN** its closed harness shape permits that property

#### Scenario: A pack names its reach

- **WHEN** a pack uses `harness:rootShape` to name a node shape
- **THEN** the property does not infer that the pack is a hook rule

---
change_id: CHG-0000
spec_sha256: ""          # hash of the spec.md this was drafted from, filled in by the engine
---

# Tech Plan: <title>

<!-- Drafted by the architect agent. It is the only shared ground for the dev, test and e2e agents:
     they cannot see each other's work, so whatever is unclear here will not line up.
     The comments starting with @ at the end of headings and field lines are the stable identifiers the engine reads
     (docs/design/02-engine.md section 24). Keep them exactly as they are: do not remove, rename or move them. -->

## 1. Overview <!-- @overview -->

<!-- The approach in a few sentences, and the options considered but not taken, with reasons. -->

## 2. Contract changes <!-- @contract-changes -->

<!-- The details are the diff under contracts/ (and the other contract kinds in aipm.yaml); this is a summary with compatibility. -->

| File | Summary | Backward compatible |
|---|---|---|
| `contracts/api.openapi.yaml` |  |  |
| `contracts/schema.sql` |  |  |
| `contracts/ui-manifest.yaml` |  |  |

<!-- Write "none" if there are none. Name each new one and what it is for. This decides whether the plan needs human approval. -->

- New external dependencies or services <!-- @new-dependencies -->:

## 3. Data migration and rollback <!-- @migration-rollback -->

<!-- Required when a contract change is not backward compatible, or the lane is critical. Staged rollout is required only for critical. -->

- Migration steps <!-- @migration-steps -->:
- Rollback steps <!-- @rollback-steps -->:
- Data loss after rollback:
- Staged rollout <!-- @staged-rollout -->:

## 4. Tasks <!-- @tasks -->

<!-- One level-3 heading per task, matching the tasks in trace.yaml. Tasks that can run in parallel must not share files. -->

### T-01 <name>

- Role: dev
- Covers: AC-1
- Files: `src/orders/**`
- Depends on: none
- What to do:
- Done when:

### T-02 <name>

- Role: test
- Covers: AC-1
- Files: `tests/unit/orders/**`
- Depends on: none
- What to do:
- Done when:

## 5. Test design <!-- @test-design -->

<!-- One level-3 heading per test, matching the tests in trace.yaml.
     Write inputs and expectations clearly enough that the test agent can write them without seeing the implementation. -->

### TS-01 <name>

- Kind: unit
- Verifies: AC-1
- Task: T-02
- Input:
- Expected:

## 6. Monitoring <!-- @monitoring -->

<!-- At least one monitor per measurable SC, matching the monitors in trace.yaml.
     New instrumentation is itself a task in section 4. -->

| Monitor | Success criterion | Source | Target | Incident threshold |
|---|---|---|---|---|
| M-1 | SC-1 |  |  |  |

## 7. Risks <!-- @risks -->

| Risk | Likelihood | Impact | Response |
|---|---|---|---|
|  |  |  |  |

<!-- Review comments and verdicts do not go here: the reviewer uses aipm review comment / resolve / done, the architect
     aipm review request / respond, and the engine records them (aipm review show). If the plan, contracts or trace
     change after review, it has to be reviewed again before leaving the architect stage. -->

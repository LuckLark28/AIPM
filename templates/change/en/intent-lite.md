---
change_id: CHG-0000
title: One line describing this change
origin: human            # human | metrics | feedback | ticket | incident | postmortem
origin_refs: []
---

# Intent (lite): <title>

<!-- Only for the minor lane. Approved together with the tech plan at the architect exit.
     The comments starting with @ at the end of headings and field lines are the stable identifiers the engine reads
     (docs/design/02-engine.md section 24). Keep them exactly as they are: do not remove, rename or move them. -->

## 1. Problem <!-- @problem -->

<!-- What happens now, and what should happen. -->

## 2. Basis <!-- @basis -->

<!-- One of:
  - the implementation departs from an existing acceptance criterion: name it, e.g. CHG-0012:AC-3
  - no user-visible behaviour changes: say which kind (copy, configuration, refactoring, dependency upgrade) -->

## 3. Success criteria <!-- @success-criteria -->

### SC-1 <name>

- Statement <!-- @statement -->:
- Measurable: no
- Reason: the tests for the referenced acceptance criteria pass

## 4. Confirmed not touched <!-- @lite-confirm -->

<!-- If any item below does not hold, the change is moved to the feature lane automatically. -->

- [ ] Does not change `contracts/`
- [ ] Adds no acceptance criteria
- [ ] Touches no authentication, payment, data migration or compliance paths

## 5. Assumptions made by the AI <!-- @assumptions -->

| # | Assumption | What breaks if it is wrong |
|---|---|---|
| 1 |  |  |

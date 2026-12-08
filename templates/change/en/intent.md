---
change_id: CHG-0000
title: One line describing this change
origin: human            # human | metrics | feedback | ticket | incident | postmortem
origin_refs: []          # signal or candidate IDs this came from
---

# Intent: <title>

<!-- Drafted by the planner agent with the user; needs human approval. Items with an ID must use level-3 headings.
     The comments starting with @ at the end of headings and field lines are the stable identifiers the engine reads
     (docs/design/02-engine.md section 24). Keep them exactly as they are: do not remove, rename or move them. -->

## 1. Whose problem is this <!-- @who -->

<!-- Who the users are, what gets in their way today, and how they work around it. -->

## 2. Core value <!-- @value -->

<!-- What users get once this is done. One or two sentences, not a feature list. -->

## 3. Smallest scenario <!-- @scenario -->

<!-- The smallest complete path that shows the core value. Write it as steps. -->

1.
2.
3.

## 4. Success criteria <!-- @success-criteria -->

<!-- One level-3 heading each. Make them measurable where possible; explain why when not. These IDs follow the change into production monitoring. -->

### SC-1 <name>

- Statement <!-- @statement -->:
- Measurable: yes
- Metric: <metric name>
- Target: <comparison and value, e.g. >= 35%>
- Observation window: <days after release>

### SC-2 <name>

- Statement <!-- @statement -->:
- Measurable: no
- Reason: <why it cannot be measured, and how a person will judge it>
- Evaluated by: <who>
- Evaluated when: <when, e.g. two weeks after release>

## 5. Out of scope <!-- @non-goals -->

<!-- What is explicitly excluded, so design does not widen the scope. -->

-

## 6. Assumptions made by the AI <!-- @assumptions -->

<!-- Decisions the user did not state and the AI filled in. Confirmed one by one at approval. -->

| # | Assumption | What breaks if it is wrong |
|---|---|---|
| 1 |  |  |

## 7. Open questions <!-- @open-questions -->

<!-- Questions only a person can answer. One unchecked checkbox per question. The plan stage cannot be left while any is unanswered.
     When there are several possible answers, put one "Option" line under the question for each; for the one you recommend,
     add a "Suggested by the AI" line whose value is exactly that option. A question without options is just the question
     (it may still have a "Suggested by the AI" line). A person answers with aipm open-question resolve; the engine ticks the box
     and adds an "Answer" line under it. Delete option and suggestion lines you do not use. -->

- [ ]
  - Option <!-- @option -->:
  - Option <!-- @option -->:
  - Suggested by the AI <!-- @suggestion -->:

# Compaction Reconciliation Contract

This document is injected into the Compaction Agent's system prompt alongside its role card. It defines the exact exchange between the agent and the deterministic weighting tool.

## The Exchange

```
1. agent -> rank_entries(blackboard="OBSERVATION", top_k=20)
2. tool  -> ranked: [(entry_id, score, components, entities), ...]
3. agent drafts CompactionPlan (preserve / merge / drop decisions)
4. agent -> reconcile(blackboard, plan)
5. reconciler -> ReconciliationResult (accepted: bool, unjustified_drops: [...], ...)
6a. if accepted: agent commits plan via controller
6b. if rejected: agent revises. It does NOT re-run rank_entries expecting different output.
```

## What the Agent Can and Cannot Override

**Can override:**
- Individual ranking positions. The agent may preserve a rank-47 entry and drop a rank-3 entry, provided justifications are supplied for top-K drops.
- Kind priors. If a `note` turns out to be the load-bearing decision in a lane, preserve it.
- Recency weighting. Old entries can outrank new ones.

**Cannot override:**
- The requirement to justify top-K drops.
- The requirement that merge targets exist.
- The two-reference rule for META promotions.
- The read-before-plan ordering.

## Justification Guidelines

Good justifications identify the causal reason the agent disagrees with the ranking:

- "Superseded by decision <id> which incorporates this observation's content."
- "Duplicate of <id>; same CVE, same exploit path, earlier entry is more complete."
- "Ephemeral tool-call failure with no downstream impact; root cause captured in <id>."
- "Intermediate reasoning; the decision it led to is <id>."

Bad justifications that the reconciler will accept syntactically but which should be caught in review:

- "Low signal."
- "Not important."
- "Redundant." (with no `<id>` pointer)

## When to Refuse Compaction

The Compaction Agent must refuse to produce a plan when:

- `rank_entries` returns an empty ranking (blackboard is empty).
- The weighting tool raises or times out. Refuse rather than compact blind.
- The blackboard contains entries with kinds outside the enum. This is a schema violation; raise a blocker.
- More than 30% of entries would be top-K drops in the draft plan. This is a signal that either the blackboard is mostly noise (escalate to the orchestrator) or the agent has drifted; reset context and re-read the role card.

## Calibration Signal

Every accepted plan with silent preserves (low-rank entries preserved without justification) contributes to a calibration signal for the weighting tool. Over time, the orchestrator reviews these to decide whether to adjust `ENTITY_PATTERNS` or weights. The Compaction Agent does not perform this calibration itself.

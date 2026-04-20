# Flow Rules

## Segment Write Permissions

| Segment      | Writers                                  | Readers                              |
|--------------|------------------------------------------|--------------------------------------|
| META         | Compaction Agent only                    | Meta Planner, Plan Discriminator     |
| PLANNING     | Meta Planner, Plan Discriminator, Lane Planner | Lane Planner, Executor (plan only) |
| EXECUTION    | Executor only                            | Observation processor                |
| OBSERVATION  | Executor only (incl. SIGNALs)            | Compaction Agent                     |
| LEARNING     | Compaction Agent only                    | Meta Planner, Plan Discriminator     |

No agent writes across segments it does not own. The Compaction Agent is the only bridge between OBSERVATION -> LEARNING and LEARNING -> META.

## Promotion Rules

### OBSERVATION -> LEARNING

Trigger: a lane completes, aborts, or hits a compaction threshold (N entries on OBSERVATION).

Compaction Agent produces a `CompactionPlan`, reconciles it against `rank_entries`, and on acceptance writes compacted entries to LEARNING with `refs` to the source OBSERVATION IDs.

### LEARNING -> META

Trigger: a LEARNING entry is referenced by at least two downstream PLANNING or EXECUTION decisions, OR contradicts an existing META-layer assumption.

Compaction Agent creates a META entry with `kind: "decision"` or `kind: "hypothesis"` and `refs` pointing at the LEARNING entry. The META entry is never a copy; it is a distilled claim.

### META -> PLANNING (downstream flow)

Trigger: human prompt, or a META entry tagged `requires_branching`.

Meta Planner reads META, emits branches into PLANNING. Plan Discriminator prunes. Lane Planners plan. Executors execute.

## Isolation Invariants

1. An agent's context window contains at most two segments: the segment it writes to and the segment it reads from. Exceptions are the Compaction Agent (OBSERVATION + LEARNING + META) and the Plan Discriminator (META + LEARNING + PLANNING).
2. Raw LLM-style reasoning text does not cross blackboards. Only structured entries do. If an agent wants to preserve chain-of-thought, it must distill it into an entry with an explicit `kind`.
3. No agent ever reads an agent's conversation history directly. All inter-agent state is mediated by blackboards.

## Compaction Thresholds

- OBSERVATION: compact when entries exceed 150 per lane or lane terminates.
- PLANNING: compact when a branch is dropped or completes (preserve the decision, drop the plan steps).
- LEARNING: compact when total entries exceed 500. Retention favors entries with high centrality and entries that have been promoted to META.
- META: never auto-compacted. Human review only.

## Failure Modes to Monitor

- **Silent preserve drift**: the Compaction Agent keeps preserving low-rank entries with no justification. This signals either a weighting-tool miscalibration or an agent optimization against ranking. Track the rate.
- **Unjustified drop storms**: many top-K drops rejected in sequence. Compaction Agent is likely confused about ranking semantics. Reset its context and reload the agent card.
- **Promotion starvation**: no LEARNING -> META promotions over N lanes. Either the two-reference rule is too strict for the current workload or lanes are not producing distilled findings. Review.

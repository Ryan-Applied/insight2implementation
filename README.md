# Agent System: Insight-to-Implementation

Three operational insights translated into a runnable multi-agent system.

## Insight -> Component Map

| Insight | Component |
|---------|-----------|
| Memory compaction drives learning (not summarization) | `agents/compaction_agent.md` + `tools/entity_weighting.py` + `tools/compaction_reconciler.py` + `tools/calibration.py` |
| Role separation by instruction saturation | `agents/meta_planner.md`, `agents/plan_discriminator.md`, `agents/lane_planner.md`, `agents/executor.md`, `agents/calibration_agent.md` |
| Segmented blackboard topology | `blackboards/*.schema.json` + `orchestration/flow_rules.md` + `orchestration/segment_controller.py` |

## System Segments

```
META         high-level hypotheses, promoted claims
PLANNING     branch creation, discrimination, lane planning
EXECUTION    reserved for future executor state
OBSERVATION  raw executor outputs and signals
LEARNING     compacted representations
```

Write permissions are enforced. Compaction Agent is the only cross-segment writer.

## Flow

```
human prompt
    |
    v
META_PLANNER (breadth) -> PLAN_DISCRIMINATOR (prune) -> LANE_PLANNER (depth)
                                                             |
                                                             v
                                                         EXECUTOR
                                                             |
                                                             v
                                                       OBSERVATION
                                                             |
                                            COMPACTION_AGENT (rank + reconcile)
                                                             |
                                                             v
                                                         LEARNING
                                                             |
                                          (>= 2 downstream refs OR contradicts_meta)
                                                             v
                                                           META
                                                             |
                                                             v
                                              (loop back to META_PLANNER)

CALIBRATION_AGENT (periodic, reads reconciliation_logs + config)
    |
    v
CalibrationProposal -> human approval -> config/weighting.json update
```

## Files

```
agents/
  meta_planner.md           breadth-first branch creator
  plan_discriminator.md     adversarial pruner
  lane_planner.md           per-branch execution planner
  executor.md               narrowest agent, runs lane plans
  compaction_agent.md       promotion authority, reconciled against ranker
  calibration_agent.md      proposes weighting config adjustments

blackboards/
  entry.schema.json         shared entry schema across segments, validated on write

config/
  weighting.json            patterns, markers, weights, priors

tools/
  entity_weighting.py       deterministic ranking with PageRank centrality,
                            first-match-wins entity extraction
  compaction_reconciler.py  contract enforcer for compaction plans
  calibration.py            offline analyzer for reconciliation logs

orchestration/
  flow_rules.md             write permissions and promotion rules
  segment_controller.py     reference enforcer with schema validation
  deployment.md             wiring guide for different runtimes

prompts/
  compaction_reconciliation.md   agent-facing reconciliation contract

runbook/
  operations.md             day-to-day procedures and failure triage

tests/
  test_entity_weighting.py  ranking, config, multilingual markers, overlap
  test_reconciler.py        reconciliation contract invariants
  test_segment_controller.py  permissions, promotion, seeding, schema

examples/
  end_to_end.py             full flow from META seed to META promotion
  calibration_demo.py       calibration loop with synthetic bias injection
```

## Running

```
# tests (39)
python -m pytest tests/ -q

# end-to-end worked example
python examples/end_to_end.py

# calibration demo
python examples/calibration_demo.py

# rank a live blackboard
python tools/entity_weighting.py path/to/observation.jsonl --top-k 20

# reconcile a plan
python tools/compaction_reconciler.py blackboard.jsonl plan.json --top-k 20

# analyze logs
python tools/calibration.py \
    --log-dir reconciliation_logs \
    --blackboard blackboards/observation.jsonl \
    --blackboard blackboards/learning.jsonl
```

## Dependencies

- Python 3.11+ (uses `X | Y` type union syntax).
- `pytest` for the test suite.
- `jsonschema` for entry schema validation. Without it, validation is skipped and a startup warning is logged.

## Key Invariants (tested)

1. Only permitted agents can write to each segment.
2. Only `compaction_agent` can promote to LEARNING or META.
3. Only `compaction_agent` can seed META, and only when META is empty.
4. META promotion requires >= 2 downstream refs OR `contradicts_meta` tag.
5. Reconciler rejects any plan with unjustified top-K drops (strict mode).
6. Reconciler rejects plans with missing merge targets.
7. Every write is validated against `entry.schema.json` before landing.
8. Entity extraction is first-match-wins on character ranges; overlapping patterns resolve by config order.
9. Ranking is deterministic: same input produces same digest.

## Key Design Decisions

- **Compaction is not summarization.** The Compaction Agent selects and structures; it does not rewrite. Preserving original decision language is an explicit rule.
- **Agent has final authority, with a paper trail.** The reconciler blocks bad plans but does not override good ones. Silent preserves are the calibration signal.
- **Ranker is deterministic by design.** No LLM calls in the weighting path. Reproducibility is worth more than a smarter ranker.
- **Calibration is proposed, not applied.** Automated weight tuning inside an agentic loop creates pathological dynamics. Human review is the gate.
- **Segments isolate context.** No agent reads another agent's conversation history. All inter-agent state is mediated by structured blackboard entries.
- **Schema validation on write, not at read.** Bad data never lands on disk. Failures surface at the source agent instead of corrupting downstream ranking and compaction.
- **seed_meta is distinct from contradicts_meta.** Seeding is a one-shot bootstrap; contradiction is an ongoing escape hatch. Conflating them destabilizes the two-reference invariant.

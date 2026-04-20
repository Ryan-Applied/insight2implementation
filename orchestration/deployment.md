# Deployment Wiring

How to map the abstract components onto real runtimes.

## Claude Code / Subagent SDK

Each agent card in `agents/` is a drop-in subagent system prompt. Register them with scoped tools:

| Agent              | Tools exposed                                                                 |
|--------------------|-------------------------------------------------------------------------------|
| meta_planner       | `read_blackboard("META")`, `read_blackboard("LEARNING")`, `write_planning`    |
| plan_discriminator | `read_blackboard("META"|"LEARNING"|"PLANNING")`, `write_planning`             |
| lane_planner       | `read_blackboard("PLANNING"|"LEARNING")`, `write_planning`, `read_tool_manifest` |
| executor           | `read_lane_plan`, `<domain tools>`, `write_observation`                       |
| compaction_agent   | `rank_entries`, `reconcile`, `read_blackboard(*)`, `promote_to_learning`, `promote_to_meta` |

Every `write_*` tool routes through `SegmentController.write` and raises on permission violations. The agent sees the exception and must re-plan.

## LangGraph / StateGraph

Each segment becomes a state slice. Transitions:

```
START -> meta_planner -> plan_discriminator -> fan_out(lane_planner) -> fan_out(executor)
executor -> compaction_trigger -> compaction_agent -> {LEARNING | META | back to meta_planner}
```

The compaction trigger is a conditional edge: fires when lane count hits a threshold or a lane terminates.

## Custom Orchestrator

Treat `SegmentController` as the state store. Agents are stateless workers that:

1. Pull their inputs via `read(segment)`.
2. Produce structured output.
3. Push via `write(...)` or a promotion call.

No agent holds long-lived context. Restarting an agent and re-reading its segments reproduces identical behavior.

## Context Budget Per Agent

Rough envelope, adjust per model:

| Agent              | Role card | Blackboard read budget | Tool manifest |
|--------------------|-----------|------------------------|---------------|
| meta_planner       | small     | META (full) + LEARNING (top 30) | none          |
| plan_discriminator | small     | META + LEARNING (top 50) + current PLANNING | none          |
| lane_planner       | small     | one branch + LEARNING refs + tool manifest | full          |
| executor           | tiny      | one lane plan          | full          |
| compaction_agent   | medium    | full OBSERVATION + LEARNING summaries | ranking tool only |

If a given agent's role card plus its blackboard read consistently exceeds ~30% of the model's effective context, split the agent. That's the saturation signal.

## When to Split Further

Observed signals that an agent needs splitting:

- The agent starts producing output that mixes concerns (e.g. lane planner generating cross-lane coordination).
- Output quality drops as blackboard size grows, not as task difficulty grows.
- The agent starts ignoring parts of its role card.

Typical splits:

- Compaction agent -> one per segment, plus a cross-segment promoter.
- Executor -> one per tool class (network tools, fs tools, cloud tools).
- Lane planner -> separate feasibility-checker agent ahead of the planner for branches with tricky tool preconditions.

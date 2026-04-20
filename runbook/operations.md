# Operator Runbook

How to operate the system day-to-day, and how to triage common failures.

## Daily Operations

### Healthy signals

- Acceptance rate across reconciliation logs: > 85%.
- Silent preserve rate: 5-20%. Zero is suspicious (agent is rubber-stamping the ranker). Over 30% means the ranker is miscalibrated.
- Unjustified drop rate: < 5%.
- LEARNING -> META promotion rate: at least one per 10 lanes.
- PageRank iteration count to convergence: well under the 30-iteration cap.

### Weekly calibration review

1. Run `python tools/calibration.py --log-dir reconciliation_logs --blackboard blackboards/*.jsonl`.
2. Review the `CalibrationProposal`. If `confidence == "low"`, do nothing yet.
3. For medium/high confidence proposals, copy the proposed adjustments to `config/weighting.json`.
4. Record the change in the meta-calibration journal: what changed, why, previous values.
5. Archive the reconciliation logs under a dated folder to keep the next cycle's signal clean.

## Failure Mode Triage

### "Reconciler keeps rejecting my plans"

The Compaction Agent is producing plans with unjustified top-K drops. Three possible causes:

1. **Role card drift**: the agent has been running too long and has forgotten the contract. Restart the agent with a fresh context; it only needs the role card and the reconciliation contract.
2. **Genuine disagreement**: the agent consistently disagrees with the ranker on a class of entries. Check the calibration analyzer's output. If kind lift is high on a specific kind, the ranker is under-weighting that kind and the agent is right. Run calibration and adjust config.
3. **Blackboard schema violation**: entries with unknown kinds will confuse both the ranker and the agent. Validate against `blackboards/entry.schema.json`.

### "LEARNING is growing but META never updates"

Promotion starvation. Check:

- Are PLANNING/EXECUTION entries including LEARNING refs at all? If not, the two-reference rule can never fire. The lane planner may need its role card reinforced — it should reference LEARNING entries it consumes.
- Is every claim passing via `contradicts_meta` escape hatch? That's a smell: the agent has discovered it can bypass the two-reference rule. Remove the escape hatch temporarily to see whether legitimate claims accumulate.
- Is the workload simply homogeneous? If every lane reaches the same conclusion, there's nothing contradicting META and nothing with broad downstream use. Consider seeding more diverse branches via the Meta Planner.

### "Agent is silently preserving everything"

Silent preserve rate > 30%. The agent is afraid to drop anything. Causes:

- Top-K threshold too low (e.g., k=3 on a 100-entry blackboard). Raise it.
- Role card emphasis on preservation vs. compression is imbalanced. Add explicit language that compaction is a forcing function; the LEARNING blackboard is not an archive.
- Model temperature too low, agent has locked into a "safe" pattern. Bump temperature or rotate model.

### "Entity extraction gives false positives"

Pattern ordering matters. `extract_entities` uses first-match-wins over character ranges: patterns earlier in `config/weighting.json` win when ranges overlap. Put more specific patterns first.

If overlap is still happening after reordering, check whether the patterns are truly specific enough. Two patterns that match different character ranges on the same entity (e.g., ARN and an account number inside the ARN) will both fire; that is usually correct, since the account-number-in-ARN is structurally distinct from an account number mentioned standalone.

To debug: run `python tools/entity_weighting.py path/to/blackboard.jsonl --json` and inspect the `entities` array on each scored entry.

### "PageRank scores all look the same"

The ref graph is sparse. If most entries have no refs, PageRank has nothing to work with and every node sits near the base value (1-d)/n.

This is expected for very young blackboards. It is a problem if it persists after dozens of entries have accumulated. In that case, the Executor or Lane Planner is not emitting refs when it should be. Audit a handful of recent entries; if they reference each other in prose but not via `refs[]`, the agent is not using the field correctly.

### "Writes are failing with SchemaError"

An agent emitted an entry that does not match `blackboards/entry.schema.json`. Schema validation runs inside `SegmentController._append` on every write. Common causes:

1. A `kind` value outside the enum (`hypothesis`, `observation`, `decision`, `artifact`, `signal`, `note`). Typo or an agent that decided to invent a new kind. The enum is authoritative; fix the agent, not the schema.
2. Empty `content`. An agent tried to write a placeholder entry. Do not relax the schema; fix the agent's emission path.
3. An extra field not in the schema (`additionalProperties: false`). Something is passing metadata that should live in `tags`.

If `jsonschema` is not installed, validation is skipped and a warning is logged at startup. Install it with `pip install jsonschema` in any environment you care about.

### "Compaction agent refuses to compact"

Check the refusal reason:

- "Weighting tool timed out" - restart the weighting tool. It's deterministic and fast; this should never happen in practice.
- "Schema violation on blackboard" - an entry with an unknown kind got written. Grep for it, fix the writer.
- "More than 30% top-K drops" - blackboard is mostly noise. Check the Executor: it may be emitting too many notes/thinking-aloud entries. Tighten its role card.

## Adding a New Entity Pattern

1. Edit `config/weighting.json`. Add the pattern to `entity_patterns`.
2. Put the more specific pattern earlier in the list, though current implementation does not enforce first-match-wins.
3. Run the test suite: `python -m pytest tests/ -q`.
4. If tests pass, run `tools/entity_weighting.py` on a live blackboard with `--json` and eyeball extraction quality.
5. Record the change in the meta-calibration journal.

## Adding Markers in a New Language

1. Edit `config/weighting.json`. Add a new language key to `decision_markers` and/or `ephemeral_markers`.
2. Markers are substring-matched case-insensitive. Include word-boundary concerns in your choice of terms.
3. Run `tests/test_entity_weighting.py` to confirm no regressions.
4. Verify on a sample blackboard in that language.

## Splitting an Agent (Saturation Observed)

When you observe output quality degrading as blackboard size grows rather than task difficulty growing, the agent is saturating. Procedure:

1. Identify what the agent is mixing: typically planning concerns plus execution concerns, or cross-lane concerns inside a single lane.
2. Create two role cards with tighter optics. Give each its own instruction envelope.
3. Update the flow rules document to include the new agent and its segment read/write permissions.
4. Add the agent to `WRITE_PERMISSIONS` in `segment_controller.py`.
5. Add a test confirming the new agent's permission boundary.
6. Retire the old agent in one cycle; do not run them in parallel.

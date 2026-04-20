"""
End-to-end worked example.

This script exercises the full system once, from an initial META hypothesis
through lane execution, compaction, and META promotion. It stubs out the LLM
agents with deterministic functions so you can run it offline.

The goal is not to demonstrate agent intelligence; it's to demonstrate that
every contract and invariant in the system works when wired together.

Run: python examples/end_to_end.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "orchestration"))

from compaction_reconciler import (  # noqa: E402
    CompactionItem,
    CompactionPlan,
    reconcile,
    write_reconciliation_log,
)
from entity_weighting import rank_entries  # noqa: E402
from segment_controller import SegmentController  # noqa: E402


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _banner(msg: str) -> None:
    print(f"\n{'=' * 78}\n{msg}\n{'=' * 78}")


def run(root: Path) -> None:
    ctrl = SegmentController(root)
    log_dir = root / "reconciliation_logs"

    # ------------------------------------------------------------------
    # Seed: initial META hypothesis via the dedicated one-shot seed path
    # ------------------------------------------------------------------
    _banner("SEED: initial META hypothesis")
    ctrl.seed_meta(
        "compaction_agent",
        claim="Hypothesis: supply chain simbox implants use SNTP for staging",
        kind="hypothesis",
    )

    # ------------------------------------------------------------------
    # META planner proposes branches (stubbed)
    # ------------------------------------------------------------------
    _banner("META PLANNER: propose branches")
    branches = [
        {"branch_id": "br_sntp_verify", "hypothesis": "SNTP staging is present in all 4 sampled firmware builds",
         "rationale": "Confirms or falsifies the META hypothesis directly."},
        {"branch_id": "br_alt_channel", "hypothesis": "An alternative covert channel exists alongside SNTP",
         "rationale": "Breadth: the META hypothesis may be incomplete."},
        {"branch_id": "br_telemetry", "hypothesis": "Firmware emits identifying telemetry prior to staging",
         "rationale": "Novelty: would yield detection signatures independent of payload."},
    ]
    for br in branches:
        ctrl.write(
            "PLANNING", "meta_planner", "hypothesis",
            f"{br['branch_id']}: {br['hypothesis']}. {br['rationale']}",
            tags=[br["branch_id"]],
        )

    # ------------------------------------------------------------------
    # Plan discriminator prunes (stubbed: drops br_telemetry, promotes others)
    # ------------------------------------------------------------------
    _banner("PLAN DISCRIMINATOR: prune")
    ctrl.write(
        "PLANNING", "plan_discriminator", "decision",
        "Promoted br_sntp_verify (priority 1), br_alt_channel (priority 2). "
        "Dropped br_telemetry: out of scope for current lane capacity.",
        tags=["discrimination"],
    )

    # ------------------------------------------------------------------
    # Lane planner for br_sntp_verify (stubbed)
    # ------------------------------------------------------------------
    _banner("LANE PLANNER: br_sntp_verify")
    ctrl.write(
        "PLANNING", "lane_planner", "decision",
        "Lane plan for br_sntp_verify: unpack firmware, grep for SNTP references, "
        "correlate with known implant signatures CVE-2024-12345.",
        tags=["lane_plan", "br_sntp_verify"],
    )

    # ------------------------------------------------------------------
    # Executor runs, emits observations
    # ------------------------------------------------------------------
    _banner("EXECUTOR: run and emit observations")
    obs1 = ctrl.write("OBSERVATION", "executor", "observation",
                      "Sample 1 firmware: SNTP staging confirmed at offset 0x4A8C, CVE-2024-12345 present")
    obs2 = ctrl.write("OBSERVATION", "executor", "observation",
                      "Sample 2 firmware: SNTP staging confirmed, distinct implant variant, CVE-2024-12345 present")
    obs3 = ctrl.write("OBSERVATION", "executor", "observation",
                      "Sample 3 firmware: no SNTP reference found; uses alternative C2 via T1071.004 MQTT")
    obs4 = ctrl.write("OBSERVATION", "executor", "note",
                      "trying a different grep, maybe I missed something")
    obs5 = ctrl.write("OBSERVATION", "executor", "observation",
                      "Sample 4 firmware: SNTP staging confirmed")
    decision = ctrl.write(
        "OBSERVATION", "executor", "decision",
        "Root cause confirmed: 3 of 4 samples use SNTP staging; sample 3 is a variant using MQTT (T1071.004). "
        "META hypothesis is PARTIALLY FALSIFIED - staging channel is not universal.",
        refs=[obs1.entry_id, obs2.entry_id, obs3.entry_id, obs5.entry_id],
    )

    # ------------------------------------------------------------------
    # Compaction: rank, plan, reconcile, apply
    # ------------------------------------------------------------------
    _banner("COMPACTION AGENT: rank OBSERVATION")
    observation_entries = ctrl.read("OBSERVATION")
    ranked = rank_entries(observation_entries, top_k=4)
    for s in ranked:
        print(f"  {s.score:6.3f}  {s.entry_id}  kind={next(e.kind for e in observation_entries if e.entry_id == s.entry_id)}")

    _banner("COMPACTION AGENT: draft plan")
    plan = CompactionPlan(
        plan_id="compact-OBSERVATION-e2e-1",
        segment="OBSERVATION",
        created_at=_now(),
        summary=(
            "Preserve the decision and the three confirming observations. Merge obs5 into the decision "
            "since it adds no new entity. Drop obs4 (ephemeral reasoning, superseded by decision)."
        ),
        items=[
            CompactionItem(entry_id=decision.entry_id, action="preserve"),
            CompactionItem(entry_id=obs1.entry_id, action="preserve"),
            CompactionItem(entry_id=obs2.entry_id, action="preserve"),
            CompactionItem(entry_id=obs3.entry_id, action="preserve",
                           justification="Falsifying sample, critical to preserve despite lower rank"),
            CompactionItem(entry_id=obs5.entry_id, action="merge",
                           merge_target=decision.entry_id,
                           justification="Adds no entity beyond what the decision already references"),
            CompactionItem(entry_id=obs4.entry_id, action="drop",
                           justification="Ephemeral reasoning, no downstream refs, superseded by decision"),
        ],
    )
    result = reconcile(observation_entries, plan, top_k=4, strict=True)
    print(f"  reconciliation accepted: {result.accepted}")
    print(f"  silent preserves: {result.silent_preserves}")
    print(f"  notes: {result.notes}")
    write_reconciliation_log(result, log_dir)
    assert result.accepted, "reconciliation must pass in the worked example"

    # ------------------------------------------------------------------
    # Promote to LEARNING
    # ------------------------------------------------------------------
    _banner("COMPACTION AGENT: promote to LEARNING")
    learning = ctrl.promote_to_learning(
        "compaction_agent",
        content=(
            "Pattern: 3 of 4 sampled simbox firmware builds use SNTP staging (CVE-2024-12345); "
            "one variant uses MQTT (T1071.004). Staging channel is not universal across the supply chain."
        ),
        source_refs=[obs1.entry_id, obs2.entry_id, obs3.entry_id, obs5.entry_id, decision.entry_id],
        tags=["simbox", "staging", "partial_falsification"],
    )
    print(f"  LEARNING entry: {learning.entry_id}")

    # ------------------------------------------------------------------
    # Downstream references (simulated - another lane consumes this)
    # ------------------------------------------------------------------
    _banner("SIMULATED DOWNSTREAM: two planning entries reference LEARNING")
    ctrl.write("PLANNING", "lane_planner", "decision",
               "Next lane: hunt MQTT variants across remaining firmware set",
               refs=[learning.entry_id])
    ctrl.write("PLANNING", "lane_planner", "decision",
               "Detection lane: signature for both SNTP and MQTT staging paths",
               refs=[learning.entry_id])

    # ------------------------------------------------------------------
    # Promote to META
    # ------------------------------------------------------------------
    _banner("COMPACTION AGENT: promote to META")
    meta = ctrl.promote_to_meta(
        "compaction_agent",
        learning.entry_id,
        claim="Simbox supply chain implants use multiple staging channels; SNTP is the dominant but not exclusive path.",
        kind="decision",
    )
    print(f"  META entry: {meta.entry_id}")

    # ------------------------------------------------------------------
    # Final stats
    # ------------------------------------------------------------------
    _banner("FINAL STATS")
    print(json.dumps(ctrl.stats(), indent=2))
    print(f"\nblackboards at: {root}")
    print(f"reconciliation logs at: {log_dir}")


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        run(Path(td))
